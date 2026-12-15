from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from controlpanel.api.auth0 import ExtendedAuth0
from controlpanel.api.cluster import App as AppManager
from controlpanel.api.github import GithubAPI, extract_repo_info_from_url
from controlpanel.api.models import App, User


class Command(BaseCommand):
    help = "Rotate app Auth0 client secrets and update GitHub environment secrets."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True, help="Control Panel username")
        parser.add_argument("--apps", help="Comma-separated app names; omit to process all apps")
        parser.add_argument("--client-ids", help="Comma-separated Auth0 client IDs to process")

    def handle(self, *args, **options):
        try:
            user = User.objects.get(username=options["username"])
        except User.DoesNotExist as error:
            raise CommandError("Control Panel user not found.") from error

        token = user.github_api_token
        if not token:
            raise CommandError("No GitHub token found for this user.")

        apps = App.objects.all()
        client_counts = Counter(
            info["client_id"]
            for app in apps
            for info in app.auth_settings.values()
            if info.get("client_id")
        )
        if options["apps"] is not None:
            names = [name.strip() for name in options["apps"].split(",")]
            if not all(names):
                raise CommandError("--apps must contain comma-separated app names.")
            apps = apps.filter(name__in=names)
            missing = set(names) - set(apps.values_list("name", flat=True))
            if missing:
                raise CommandError(f"Apps not found: {', '.join(sorted(missing))}")

        client_ids = None
        if options["client_ids"] is not None:
            ids = [client_id.strip() for client_id in options["client_ids"].split(",")]
            if not all(ids):
                raise CommandError("--client-ids must contain comma-separated client IDs.")
            client_ids = set(ids)
            available_ids = {
                info["client_id"]
                for app in apps
                for info in app.auth_settings.values()
                if info.get("client_id")
            }
            missing = client_ids - available_ids
            if missing:
                raise CommandError(
                    f"Client IDs not found in selected apps: {', '.join(sorted(missing))}"
                )

        auth0 = ExtendedAuth0()
        failures = 0
        failed_client_ids = set()
        for app in apps:
            for env_name, info in app.auth_settings.items():
                client_id = info.get("client_id")
                if not client_id or (client_ids is not None and client_id not in client_ids):
                    continue
                target = f"{app.name} [{env_name}, client {client_id}]"
                if client_counts[client_id] > 1:
                    self.stderr.write(
                        f"MANUAL INTERVENTION: {target}: Auth0 client is shared; not rotated."
                    )
                    failures += 1
                    failed_client_ids.add(client_id)
                    continue

                try:
                    org, repo = extract_repo_info_from_url(app.repo_url)
                    github = GithubAPI(token, github_org=org)
                    public_key = github.get_repo_env_public_key(repo, env_name)
                except Exception as error:
                    self.stderr.write(
                        f"MANUAL INTERVENTION: {target}: GitHub access check failed "
                        f"({type(error).__name__}: {error}); not rotated."
                    )
                    failures += 1
                    failed_client_ids.add(client_id)
                    continue

                try:
                    client = auth0.clients.rotate_secret(id=client_id)
                except Exception as error:
                    self.stderr.write(
                        f"MANUAL INTERVENTION: {target}: Auth0 rotation failed "
                        f"({type(error).__name__}: {error}); outcome may be unknown. "
                        "Check the client and synchronize its GitHub secret."
                    )
                    failures += 1
                    failed_client_ids.add(client_id)
                    continue

                if not client.client_secret:
                    self.stderr.write(
                        f"MANUAL INTERVENTION: {target}: Auth0 rotated but returned no secret. "
                        "Rotate the client again and synchronize its GitHub secret."
                    )
                    failures += 1
                    failed_client_ids.add(client_id)
                    continue

                try:
                    github.create_or_update_repo_env_secret(
                        repo,
                        env_name,
                        AppManager.AUTH0_CLIENT_SECRET,
                        client.client_secret,
                        public_key=public_key,
                    )
                except Exception as error:
                    status = getattr(getattr(error, "response", None), "status_code", None)
                    detail = (
                        f"{type(error).__name__}, HTTP {status}" if status else type(error).__name__
                    )
                    self.stderr.write(
                        f"MANUAL INTERVENTION: {target}: Auth0 rotated, but GitHub update "
                        f"failed ({detail}). Fix access and rerun for this client "
                        "to rotate and synchronize its secret."
                    )
                    failures += 1
                    failed_client_ids.add(client_id)
                    continue

                self.stdout.write(f"Rotated and updated {target}.")

        if failures:
            raise CommandError(
                f"{failures} environment(s) require manual intervention. "
                f"Failed client IDs: {','.join(sorted(failed_client_ids))}"
            )

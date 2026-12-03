import django
from django.conf import settings
from django.core.management import call_command

if __name__ == "__main__":
    django.setup()
    backend = settings.MAILERS.get("default", {}).get("BACKEND")
    if backend == "django.core.mail.backends.dummy.EmailBackend":
        settings.SILENCED_SYSTEM_CHECKS = [
            *settings.SILENCED_SYSTEM_CHECKS,
            "mail.E001",
        ]
    call_command("check", deploy=True)

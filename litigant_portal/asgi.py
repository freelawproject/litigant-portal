import os

from django.conf import settings
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "litigant_portal.settings")

application = get_asgi_application()

if settings.DEBUG and not settings.USE_S3:
    application = ASGIStaticFilesHandler(application)

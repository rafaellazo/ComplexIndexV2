"""Pruebas aisladas de la instalación y de los archivos del usuario."""
from tempfile import TemporaryDirectory
from .settings import *

_test_root = TemporaryDirectory()
MEDIA_ROOT = _test_root.name
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

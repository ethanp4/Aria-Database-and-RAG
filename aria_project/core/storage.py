"""Production static files storage (settings STORAGES when DEBUG is off)."""
import logging

from whitenoise.storage import CompressedManifestStaticFilesStorage

logger = logging.getLogger(__name__)


class ForgivingManifestStaticFilesStorage(CompressedManifestStaticFilesStorage):
    """whitenoise's hashed, compressed storage, except that a path missing from the manifest gets
    its plain /static/ URL (a broken image) instead of raising ValueError, which would turn every
    page showing that product (home, browse, cart, checkout) into a 500.

    Product.image is a static path typed by an admin; the product form rejects paths that don't
    resolve, but a file can still go missing later (renamed, or edited in the database).
    """
    manifest_strict = False

    def stored_name(self, name):
        try:
            return super().stored_name(name)
        except ValueError:  # not in the manifest and not in STATIC_ROOT either
            logger.warning('Static file %r is missing from the manifest; serving it unhashed.', name)
            return name

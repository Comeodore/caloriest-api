import logging

from google.api_core.exceptions import FailedPrecondition, NotFound

logger = logging.getLogger(__name__)


class FirestoreClient:
    def __init__(self, project_id: str = ""):
        self._project_id = project_id or None
        self._db = None

    @property
    def enabled(self) -> bool:
        return self._db is not None

    def connect(self) -> None:
        if self._db is not None:
            return
        try:
            import firebase_admin
            from firebase_admin import firestore

            if not firebase_admin._apps:
                options = {"projectId": self._project_id} if self._project_id else None
                firebase_admin.initialize_app(options=options)
            self._db = firestore.client()
            logger.info("✅ Firestore connected")
        except Exception as e:
            logger.warning(f"⚠️ Firestore init failed ({e}); emoji backfill disabled")
            self._db = None

    def client(self):
        return self._db

    def update_if_unchanged(self, snapshot, fields: dict) -> bool:
        """Writes only while the document is still as it was read; False when it was edited or deleted since."""
        unchanged = self._db.write_option(last_update_time=snapshot.update_time)
        try:
            snapshot.reference.update(fields, option=unchanged)
        except (FailedPrecondition, NotFound):
            return False
        return True

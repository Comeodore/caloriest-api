import logging

logger = logging.getLogger(__name__)

# Far below the 500 writes of one commit: its size limit also counts the index entries of what it deletes.
DELETE_BATCH = 100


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
            logger.warning(f"⚠️ Firestore init failed ({e}); an old build cannot delete its account")
            self._db = None

    def client(self):
        return self._db

    def delete_user(self, uid: str) -> int:
        """Deletes users/{uid} and everything below it; returns how many documents were below.

        Raises when anything could not be deleted, and may then be called again.
        """
        if not isinstance(uid, str) or not uid or "/" in uid:
            raise ValueError("not a user id")
        if self._db is None:
            raise RuntimeError("Firestore is not connected")
        user = self._db.collection("users").document(uid)
        # Not client.recursive_delete(): it returns normally even when its writes failed.
        below = [
            snapshot.reference
            for collection in user.collections()
            for snapshot in collection.recursive().select(["__name__"]).stream()
        ]
        if not all(reference.path.startswith(f"users/{uid}/") for reference in below):
            raise RuntimeError("refusing to delete documents outside the account")
        for start in range(0, len(below), DELETE_BATCH):
            batch = self._db.batch()
            for reference in below[start : start + DELETE_BATCH]:
                batch.delete(reference)
            batch.commit()
        user.delete()
        return len(below)

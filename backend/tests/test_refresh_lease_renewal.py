
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ingestion import pipeline
from app.models.repository import Repository


class LeaseRenewalDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        Repository.__table__.create(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

        self.session_patch = patch.object(
            pipeline, "SessionLocal", self.SessionLocal
        )
        self.session_patch.start()

        self.repository_id = "repository-lease-test"
        self.owner = "worker-a"
        self.epoch = 7
        self.now = datetime.utcnow()

        with self.SessionLocal() as db:
            db.add(
                Repository(
                    id=self.repository_id,
                    normalized_url="https://github.com/example/repo",
                    provider="github",
                    tracked_branch="main",
                    git_dir="/tmp/repo.git",
                    refresh_state="running",
                    refresh_generation_id=None,
                    refresh_owner=self.owner,
                    refresh_epoch=self.epoch,
                    refresh_heartbeat_at=self.now,
                    refresh_lease_expires_at=self.now + timedelta(minutes=10),
                    created_at=self.now,
                    updated_at=self.now,
                )
            )
            db.commit()

    def tearDown(self):
        self.session_patch.stop()
        self.engine.dispose()

    def test_renewal_is_visible_from_independent_session(self):
        renewed_at = self.now + timedelta(seconds=30)

        pipeline._renew_lease(
            None, self.repository_id, self.owner, self.epoch, renewed_at
        )

        with self.SessionLocal() as fresh_db:
            repository = fresh_db.get(Repository, self.repository_id)
            self.assertEqual(repository.refresh_heartbeat_at, renewed_at)
            self.assertEqual(
                repository.refresh_lease_expires_at,
                renewed_at + timedelta(minutes=10),
            )

    def test_expired_lease_cannot_be_renewed(self):
        with self.SessionLocal() as db:
            repository = db.get(Repository, self.repository_id)
            repository.refresh_lease_expires_at = self.now - timedelta(seconds=1)
            db.commit()

        with self.assertRaises(pipeline.GenerationWriteError):
            pipeline._renew_lease(
                None, self.repository_id, self.owner, self.epoch, self.now
            )

    def test_stale_owner_and_epoch_cannot_renew(self):
        cases = [
            ("another-worker", self.epoch),
            (self.owner, self.epoch + 1),
        ]

        for owner, epoch in cases:
            with self.subTest(owner=owner, epoch=epoch):
                with self.assertRaises(pipeline.GenerationWriteError):
                    pipeline._renew_lease(
                        None, self.repository_id, owner, epoch, self.now
                    )


class SharedHeartbeatStateTests(unittest.TestCase):
    def test_main_thread_renewal_updates_shared_success_timestamp(self):
        state = {
            "ownership_error": None,
            "heartbeat_error": None,
            "transient_error": None,
            "last_success": 10.0,
            "lock": threading.Lock(),
        }

        with (
            patch.object(pipeline, "_renew_lease") as renew,
            patch.object(pipeline, "monotonic", return_value=42.0),
        ):
            pipeline._renew_lease_and_record(
                None, "repo", "owner", 3, state
            )

        renew.assert_called_once()
        self.assertEqual(state["last_success"], 42.0)

    def test_worker_failure_clock_uses_shared_main_thread_success(self):
        state = {
            "last_success": 100.0,
            "lock": threading.Lock(),
        }

        with patch.object(pipeline, "monotonic", return_value=125.0):
            self.assertEqual(
                pipeline._seconds_since_lease_success(state), 25.0
            )

        with patch.object(pipeline, "monotonic", return_value=150.0):
            pipeline._record_lease_success(state)

        with patch.object(pipeline, "monotonic", return_value=151.0):
            self.assertEqual(
                pipeline._seconds_since_lease_success(state), 1.0
            )

    def test_failure_threshold_comes_from_lease_configuration(self):
        with (
            patch.object(pipeline, "LEASE", timedelta(minutes=12)),
            patch.object(pipeline, "HEARTBEAT_STALE", timedelta(minutes=3)),
        ):
            self.assertEqual(
                pipeline._heartbeat_failure_after_seconds(), 9 * 60
            )

    def test_main_thread_does_not_record_success_if_renewal_fails(self):
        state = {
            "ownership_error": None,
            "heartbeat_error": None,
            "transient_error": None,
            "last_success": 10.0,
            "lock": threading.Lock(),
        }

        with (
            patch.object(
                pipeline,
                "_renew_lease",
                side_effect=pipeline.GenerationWriteError("lease lost"),
            ),
            patch.object(pipeline, "monotonic", return_value=42.0),
        ):
            with self.assertRaises(pipeline.GenerationWriteError):
                pipeline._renew_lease_and_record(
                    None, "repo", "owner", 3, state
                )

        self.assertEqual(state["last_success"], 10.0)


class LeaseHeartbeatWorkerTests(unittest.TestCase):
    def test_heartbeat_runs_while_main_thread_is_blocked(self):
        renewed = threading.Event()
        stop = threading.Event()
        state = {
            "ownership_error": None,
            "heartbeat_error": None,
            "transient_error": None,
        }

        def fake_renew(*args):
            renewed.set()

        with patch.object(pipeline, "_renew_lease", side_effect=fake_renew):
            worker = threading.Thread(
                target=pipeline._lease_heartbeat_worker,
                args=("repo", "owner", 1, stop, state, 0.01),
            )
            worker.start()

            # Simulate a blocking inference operation on the main thread.
            self.assertTrue(renewed.wait(timeout=2))

            stop.set()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())

    def test_ownership_loss_is_reported_and_worker_exits(self):
        stop = threading.Event()
        state = {
            "ownership_error": None,
            "heartbeat_error": None,
            "transient_error": None,
        }

        def lost_lease(*args):
            raise pipeline.GenerationWriteError("ownership changed")

        with patch.object(pipeline, "_renew_lease", side_effect=lost_lease):
            worker = threading.Thread(
                target=pipeline._lease_heartbeat_worker,
                args=("repo", "owner", 1, stop, state, 0.01),
            )
            worker.start()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertIsNotNone(state["ownership_error"])
        with self.assertRaises(pipeline.GenerationWriteError):
            pipeline._check_lease_heartbeat(state)


if __name__ == "__main__":
    unittest.main()

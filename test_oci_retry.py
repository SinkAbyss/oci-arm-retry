"""Offline regression tests. Never read ~/.oci or make live requests."""
import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import patch

import oci
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import oci_retry as job
from osaka import Cloud, Guard, SHAPE, TAG, read_ssh_public_key


class OfflineCloud(Cloud):
    scope = "scope"
    compartment = "target"
    subnet = "subnet"
    key = "example"
    vm = None
    error = None

    def __init__(self):
        self.submissions = []

    def find(self, state):
        return self.vm

    def preflight(self, cpu):
        return Record(id="image"), "AD-1"

    def launch(self, details, token):
        self.submissions.append((details.shape_config.ocpus, token))
        if self.error:
            raise self.error
        self.vm = Record(id="created", lifecycle_state="RUNNING")
        return self.vm

    def verify(self, vm, intent):
        return "192.0.2.1"


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.cloud = OfflineCloud()
        self.state = job.begin(self.cloud.scope, int(time.time()))
        self.logs = io.StringIO()
        redirect = contextlib.redirect_stdout(self.logs)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def test_only_explicit_capacity_switches_size(self):
        self.cloud.error = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of capacity for shape VM.Standard.A1.Flex in availability domain AD-1.")
        job.step(self.cloud, self.folder, self.state)
        state = job.read_state(self.folder)
        self.assertEqual(state["phase"], "WAITING")
        self.assertEqual(state["next_at"] - state["updated"], 300)
        self.assertIsNone(state["pending"])
        self.cloud.error = None
        job.step(self.cloud, self.folder, state)
        self.assertEqual([cpu for cpu, _ in self.cloud.submissions], [2, 1])
        job.step(self.cloud, self.folder, job.read_state(self.folder))
        self.assertEqual(job.read_state(self.folder)["phase"], "DONE")
        self.assertNotIn("192.0.2.1", self.logs.getvalue())

    def test_lost_response_and_delayed_visibility_do_not_retry(self):
        for err in (TimeoutError(), oci.exceptions.ServiceError(500, "InternalError", {}, "Unknown")):
            with self.subTest(error=type(err)):
                self.cloud = OfflineCloud()
                self.cloud.error = err
                job.save(self.folder, self.state)
                self.assertEqual(job.worker(self.cloud, self.folder, "watch"), 2)
                paused = job.read_state(self.folder)
                self.assertEqual(paused["phase"], "PAUSED")
                self.assertEqual(paused["pending"]["token"], self.cloud.submissions[0][1])
                with self.assertRaises(Guard):
                    job.worker(self.cloud, self.folder, "watch")
                self.assertEqual(job.worker(self.cloud, self.folder, "resume"), 2)
                self.cloud.vm = Record(id="created", lifecycle_state="RUNNING")
                self.assertEqual(job.worker(self.cloud, self.folder, "resume"), 0)
                self.assertEqual(job.worker(self.cloud, self.folder, "watch"), 0)
                self.assertEqual(len(self.cloud.submissions), 1)

    def test_worker_killed_during_launch(self):
        self.cloud.error = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            job.worker(self.cloud, self.folder, "start")
        stored = job.read_state(self.folder)
        self.assertEqual(stored["phase"], "SUBMITTING")
        self.assertEqual(stored["pending"]["token"], self.cloud.submissions[0][1])
        self.assertEqual(job.worker(self.cloud, self.folder, "watch"), 2)
        self.assertEqual(len(self.cloud.submissions), 1)

    def test_auth_rejection_pauses_without_logging_request(self):
        self.cloud.error = oci.exceptions.ServiceError(401, "NotAuthenticated", {}, "private text")
        self.assertEqual(job.worker(self.cloud, self.folder, "start"), 2)
        state = job.read_state(self.folder)
        self.assertIsNone(state["pending"])
        self.assertEqual(state["phase"], "PAUSED")
        self.assertNotIn("private text", self.logs.getvalue() + str(state))

    def test_throttle_keeps_size_and_waits_across_restarts(self):
        self.cloud.error = oci.exceptions.ServiceError(429, "TooManyRequests", {"retry-after": "960"}, "")
        with patch.object(job.time, "sleep", side_effect=KeyboardInterrupt):
            for cmd in ("start", "watch"):
                with self.assertRaises(KeyboardInterrupt):
                    job.worker(self.cloud, self.folder, cmd)
        state = job.read_state(self.folder)
        self.assertEqual(len(self.cloud.submissions), 1)
        self.assertEqual(state["misses"], 0)
        self.assertEqual(state["next_at"] - state["updated"], 960)
        self.assertIsNone(state["pending"])

    def test_unknown_usage_existing_a1_and_storage_overage_stop_launch(self):
        self.cloud.tenancy = "tenancy"
        for target, used in (("standard-a1-core-count", None),
                             ("standard-a1-memory-count", 1), ("total-storage-gb", 151)):
            def availability(service, name, compartment, **kwargs):
                usage = used if name == target and compartment == "tenancy" else 0
                return Record(data=Record(used=usage, available=500))

            self.cloud.limits = Record(get_resource_availability=availability)
            with self.subTest(limit=target), self.assertRaises(Guard):
                self.cloud.check_limits("AD-1", 1)

    def test_watch_cannot_create_new_extend_expired_or_bypass_stop(self):
        with self.assertRaises(Guard):
            job.worker(self.cloud, self.folder, "watch")
        job.save(self.folder, job.begin(self.cloud.scope, int(time.time()) - job.DURATION))
        self.assertEqual(job.worker(self.cloud, self.folder, "watch"), 3)
        self.assertEqual(job.read_state(self.folder)["phase"], "EXPIRED")
        with self.assertRaises(Guard):
            job.worker(self.cloud, self.folder, "start")
        job.save(self.folder, self.state)
        (self.folder / "STOP").touch()
        self.assertEqual(job.worker(self.cloud, self.folder, "watch"), 3)
        self.assertEqual(job.read_state(self.folder)["phase"], "STOPPED")
        self.assertFalse(self.cloud.submissions)

    def test_duplicate_process_and_different_scope_blocked(self):
        lock = self.folder / "worker.lock"
        with lock.open("a+b") as first, lock.open("a+b") as second:
            job.claim(first)
            with self.assertRaises(Guard):
                job.claim(second)
        job.save(self.folder, self.state)
        self.cloud.scope = "other"
        with self.assertRaises(Guard):
            job.worker(self.cloud, self.folder, "watch")
        self.assertFalse(self.cloud.submissions)

    def test_key_parser_drops_comment_and_rejects_private_key(self):
        path = self.folder / "test.pub"
        pub = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH)
        path.write_bytes(pub + b" private-comment\n")
        self.assertEqual(read_ssh_public_key(path), pub.decode())
        path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----", encoding="utf-8")
        with self.assertRaises(Guard):
            read_ssh_public_key(path)

    def test_real_sdk_request_serialization_with_in_memory_transport(self):
        config = dict(region="ap-osaka-1", user="ocid1.user.oc1.." + "a"*60,
                      tenancy="ocid1.tenancy.oc1.." + "a"*60, key_content="dummy",
                      fingerprint=":".join(["00"]*16))
        self.cloud.compute = oci.core.ComputeClient(config, signer=oci.signer.AbstractBaseSigner())
        calls = []

        def capture(req, *args, **kwargs):
            calls.append(req)
            return oci.response.Response(200, {}, {}, None)

        self.cloud.compute.base_client.request = capture
        details = self.cloud.details("job", 2, "image", "AD-1")
        Cloud.launch(self.cloud, details, "token")
        self.assertEqual(len(calls), 1)
        req = calls[0]
        self.assertEqual(req.header_params["opc-retry-token"], "token")
        data = json.loads(req.body)
        self.assertNotIn("faultDomain", data)
        self.assertEqual(data["shape"], SHAPE)
        self.assertEqual(data["freeformTags"][TAG], "job")
        self.assertEqual(data["shapeConfig"], {"ocpus": 2, "memoryInGBs": 12})
        self.assertEqual(data["sourceDetails"]["bootVolumeSizeInGBs"], 50)
        self.assertEqual(data["sourceDetails"]["bootVolumeVpusPerGB"], 10)
        self.assertEqual(data["createVnicDetails"], {"subnetId": "subnet", "assignPublicIp": True})

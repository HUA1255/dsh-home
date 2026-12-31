"""Offline provider examples. No service, database, credentials or HTTP required."""

import json
import unittest
from pathlib import Path


def examples(name):
    path = Path(__file__).resolve().parents[1] / "contracts" / "v1" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


class ManagedContract(unittest.TestCase):
    def test_manifest_selects_only_ready_compatible_bindings_from_known_instances(self):
        voice, content = examples("nodes")
        self.assertEqual(candidates(voice, "voice-a"), ["speech.transcribe"])
        self.assertEqual(candidates(content, "content-b"), ["text.summarize"])
        self.assertEqual(candidates(voice, "voice-b"), [])
        for key in voice:
            older = voice.copy()
            del older[key]
            self.assertEqual(candidates(older, "voice-a"), [], key)
        for key in ("major", "binding", "accepts", "produces", "execution", "ready", "id", "data_use"):
            capability = voice["capabilities"][0].copy()
            del capability[key]
            self.assertEqual(candidates(dict(voice, capabilities=[capability]), "voice-a"), [], key)
        for key, value in (("major", 2), ("ready", "true"), ("binding", "unknown"), ("produces", [])):
            cap = {**voice["capabilities"][0], key: value}
            self.assertEqual(candidates(dict(voice, capabilities=[cap]), "voice-a"), [])
        self.assertEqual(candidates(dict(voice, protocol=2), "voice-a"), [])

    def test_malformed_capability_lists_never_select_a_node(self):
        voice, content = examples("nodes")
        for node, index in ((voice, 0), (content, 1)):
            instance = node["instance_id"]
            cap = node["capabilities"][index]
            for value in (None, {}, "invalid", [cap, None]):
                with self.subTest(instance=instance, capabilities=value):
                    self.assertEqual(candidates(dict(node, capabilities=value), instance), [])
            for key in ("accepts", "produces", "data_use"):
                for value in (None, cap[key][0], {cap[key][0]: True}, [*cap[key], None]):
                    with self.subTest(instance=instance, key=key, value=value):
                        bad = {**cap, key: value}
                        self.assertEqual(candidates(dict(node, capabilities=[bad]), instance), [])


def string_list(values):
    return isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values)


def valid_voice_limits(limits):
    return (isinstance(limits, dict) and type(limits.get("max_parallel")) is int
            and limits["max_parallel"] > 0)


def candidates(doc, instance):
    """Candidate list for the meeting.minutes@1 example, before app authorization."""
    if not (isinstance(doc, dict) and doc.get("document") == "node.manifest" and type(doc.get("protocol")) is int
            and doc["protocol"] == 1 and doc.get("instance_id") == instance
            and type(doc.get("revision")) is int and doc["revision"] > 0
            and isinstance(doc.get("product_version"), str) and doc["product_version"].strip()):
        return []
    bindings = {
        "voice-a": ("beebox", "speech.transcribe", "beebox.transcription.v1", "audio.file", "transcript.md", "node_local"),
        "content-b": ("brew", "text.summarize", "brew.summary.v1", "transcript.md", "summary.md", "external_text_model"),
    }
    if instance not in bindings:
        return []
    product, role, binding, source, output, usage = bindings[instance]
    if doc.get("product") != product:
        return []
    capabilities = doc.get("capabilities")
    if not isinstance(capabilities, list) or not all(isinstance(c, dict) for c in capabilities):
        return []
    return [c["id"] for c in capabilities
            if c.get("id") == role and type(c.get("major")) is int and c["major"] == 1
            and c.get("binding") == binding and c.get("execution") == "job"
            and (product != "beebox" or valid_voice_limits(c.get("limits")))
            and string_list(c.get("accepts")) and source in c["accepts"]
            and string_list(c.get("produces")) and output in c["produces"]
            and c.get("data_use") == [usage] and c.get("ready") is True]


class PublishedCatalog(unittest.TestCase):
    def test_ready_requires_the_registered_voice_and_summary_providers(self):
        voice, content = examples("nodes")
        unavailable = [("meeting.minutes", "unavailable")]
        self.assertEqual(publish([dict(content, instance_id="voice-a"), content], "beer"), unavailable)
        self.assertEqual(publish([voice, dict(voice, instance_id="content-b")], "beer"), unavailable)
        for limits in (None, {}, {"max_parallel": True}, {"max_parallel": 0}):
            with self.subTest(limits=limits):
                cap = voice["capabilities"][0].copy()
                if limits is None:
                    del cap["limits"]
                else:
                    cap["limits"] = limits
                self.assertEqual(publish([dict(voice, capabilities=[cap]), content], "beer"), unavailable)

    def test_authorization_precedes_cache_validation_and_readiness(self):
        catalog = examples("catalog")
        doc = catalog["beer"]["response"]["body"]
        self.assertEqual(candidates(doc, doc["home_id"]), [])
        for name, pair in catalog.items():
            req, res = pair["request"], pair["response"]
            self.assertEqual((req["method"], req["path"]), ("GET", "/v1/capabilities"))
            tag = res["headers"]["ETag"]
            self.assertEqual(res["headers"]["Cache-Control"], "private, no-cache")
            if name == "unchanged":
                self.assertEqual(req["as"], catalog["beer"]["request"]["as"])
                self.assertEqual(tag, req["headers"]["If-None-Match"])
                self.assertEqual(tag, catalog["beer"]["response"]["headers"]["ETag"])
                self.assertEqual(res["status"], 304)
                self.assertNotIn("body", res)
                continue
            self.assertEqual(res["status"], 200)
            self.assertNotEqual(tag, req.get("headers", {}).get("If-None-Match"))
            body = res["body"]
            self.assertEqual((body["document"], body["protocol"], body["home_id"]),
                             ("app.catalog", 1, "home-01"))
            expected = publish(examples("nodes"), req["as"], paused=name == "paused")
            self.assertEqual([(op["id"], op["state"]) for op in body["operations"]], expected)
        voice, content = examples("nodes")
        content["capabilities"][1]["ready"] = False
        self.assertEqual(publish([voice, content], "beer"), [("meeting.minutes", "unavailable")])
        self.assertEqual(publish([voice, content], "other"), [])


def publish(nodes, caller, paused=False):
    if caller != "beer":
        return []
    voice, content = nodes
    ready = not paused and candidates(voice, "voice-a") and candidates(content, "content-b")
    return [("meeting.minutes", "ready" if ready else "unavailable")]


class DevicePairing(unittest.TestCase):
    def test_only_original_approved_device_exchanges_once_and_revocation_is_immediate(self):
        pairs = examples("pairing")
        for scenario, steps in pairs["scenarios"].items():
            with self.subTest(scenario=scenario):
                policy = Pairing()
                for name in steps:
                    pair = pairs["exchanges"][name]
                    res = pair["response"]
                    self.assertEqual(policy.apply(pair["request"], pair.get("elapsed_seconds", 0)), (res["status"], res["body"]), name)


def error(code, retryable=False):
    return {"code": code, "retryable": retryable}


class Pairing:
    """Replay one device timeline. All identity handles are symbolic."""
    state = None
    generation = 0

    def issue(self):
        self.generation += 1
        return 200, {"home_id": "home-01", "device_id": "d1", "app": "beer",
                     "expires_in_seconds": 900, "refresh_expires_in_seconds": 2592000,
                     "session": f"session-{self.generation}", "refresh": f"refresh-{self.generation}"}

    def apply(self, req, seconds):
        path, actor = req["path"], req["as"]
        if path.startswith("/admin/") and actor != "admin":
            return 403, error("FORBIDDEN")
        match req["method"], path:
            case "POST", "/v1/pairings" if req["body"]["app"] == "beer":
                self.state = "pending"
                return 201, {"pairing_id": "p1", "check_code": "123-456", "proof": "applicant",
                             "expires_in_seconds": 300, "interval_seconds": 5, "home_id": "home-01"}
            case "POST", "/admin/v1/pairings/p1/approve":
                grant = req["body"]
                if set(grant) != {"app", "targets", "check_code"} or not isinstance(grant["targets"], list):
                    return 400, error("INVALID_REQUEST")
                if grant["app"] != "beer" or grant["check_code"] != "123-456":
                    return 403, error("FORBIDDEN")
                self.state = "approved"
            case "POST", "/admin/v1/pairings/p1/deny":
                self.state = "denied"
            case "POST", "/v1/pairings/p1/exchange":
                if actor != "applicant":
                    return 403, error("FORBIDDEN")
                if seconds >= 300:
                    return 410, error("EXPIRED")
                if self.state == "approved":
                    self.state = "claimed"
                    return self.issue()
                return {"pending": (409, error("PENDING", True)), "denied": (403, error("DENIED")),
                        "claimed": (409, error("ALREADY_CLAIMED"))}[self.state]
            case "POST", "/v1/sessions/refresh":
                if self.state == "claimed" and actor == f"refresh-{self.generation}":
                    return self.issue()
                return 401, error("UNAUTHORIZED")
            case "POST", "/admin/v1/devices/d1/revoke":
                self.state = "revoked"
            case "GET", "/v1/capabilities" if self.state == "revoked":
                return 401, error("UNAUTHORIZED")
            case _:
                raise AssertionError(path)
        return 200, {"state": self.state}


class Run(unittest.TestCase):
    def test_intent_and_file_cannot_drift_or_cross_callers(self):
        pairs = examples("run")
        op = examples("catalog")["beer"]["response"]["body"]["operations"][0]
        plan, upload, submit = (pairs[k] for k in ("plan", "upload", "submit"))
        req, res = plan["request"]["body"], plan["response"]["body"]
        self.assertEqual(req["operation"], op["id"])
        self.assertEqual(req["major"], op["major"])
        self.assertEqual(req["offer_revision"], op["offer_revision"])
        self.assertIn(req["delivery_target"], op["delivery_targets"])
        self.assertEqual(req["input"]["kind"], op["input"]["kind"])
        self.assertLessEqual(req["input"]["bytes"], op["input"]["max_bytes"])
        self.assertEqual(res["outputs"], op["required_outputs"] + op["optional_outputs"])
        self.assertEqual(res["offer_revision"], op["offer_revision"])
        self.assertEqual(upload["request"]["body"]["plan_id"], res["plan_id"])
        self.assertEqual(len(upload["request"]["body"]["bytes_utf8"].encode()), req["input"]["bytes"])
        intent = {**req, "plan_id": res["plan_id"], "input": {"file_id": upload["response"]["body"]["file_id"]}}
        self.assertEqual(submit["request"]["body"], dict(intent, request_id="req-9001"))
        self.assertNotIn("caller", req)
        policy = RunHistory()
        for name in ("submit", "replay", "conflict", "lookup", "foreignLookup",
                     "progress", "foreignRun", "foreignResult", "foreignDownload"):
            pair = pairs[name]
            self.assertEqual(policy.apply(pair["request"]), pair["response"], name)


class RunHistory:
    def __init__(self):
        self.requests = {}

    def apply(self, request):
        actor, path = request["as"], request["path"]
        if request["method"] == "POST" and path == "/v1/runs":
            intent = request["body"]
            key = actor, intent["request_id"]
            if key not in self.requests:
                run_id = f"run-{83 + len(self.requests)}"
                self.requests[key] = (intent, {"run_id": run_id, "status": "queued",
                                              "status_url": f"/v1/runs/{run_id}", "poll_after_seconds": 3})
            previous, accepted = self.requests[key]
            if previous != intent:
                return {"status": 409, "body": error("REQUEST_CONFLICT")}
            return {"status": 202, "body": accepted}
        if request["method"] == "GET" and path.startswith("/v1/runs?request_id="):
            record = self.requests.get((actor, path.split("=")[1]))
            return {"status": 200, "body": {"runs": [record[1]] if record else []}}
        for (owner, _), (_, run) in self.requests.items():
            if path in (run["status_url"], run["status_url"] + "/result", "/v1/artifacts/a1/content"):
                if owner != actor:
                    return {"status": 403, "body": error("FORBIDDEN")}
                return {"status": 200, "body": {"run_id": run["run_id"], "status": "succeeded"}}
        raise AssertionError(path)


class Delivery(unittest.TestCase):
    def test_receipts_are_scoped_and_never_release_the_only_copy(self):
        x = examples("run")
        deliveries = x["deliveries"]["response"]["body"]["deliveries"]
        ledger = Receipts(deliveries)
        for case in ("legacy", "stale", "swapped", "foreignAck"):
            self.assertEqual(ledger.ack(x[case]["request"]), x[case]["response"], case)
        self.assertEqual(x["legacy"]["response"]["body"]["error_code"], "NOT_FOUND")
        self.assertEqual(ledger.pending(), {"work-inbox", "archive"})
        for _ in range(2):
            self.assertEqual(ledger.ack(x["ack"]["request"]), x["ack"]["response"])
            self.assertEqual(ledger.pending(), {"archive"})
            self.assertFalse(ledger.can_release(verified_copy=True))
        self.assertEqual(ledger.ack(x["archiveAck"]["request"]), x["archiveAck"]["response"])
        self.assertEqual(ledger.pending(), set())
        self.assertFalse(ledger.can_release(verified_copy=False))
        self.assertTrue(ledger.can_release(verified_copy=True))


class Receipts:
    def __init__(self, deliveries):
        self.deliveries = {d["delivery_id"]: d for d in deliveries}
        self.confirmed = {}

    def pending(self):
        return {d["target"] for key, d in self.deliveries.items() if key not in self.confirmed}

    def can_release(self, *, verified_copy):
        return verified_copy and not self.pending()

    def ack(self, request):
        if request["as"] != "beer":
            return {"status": 403, "body": error("FORBIDDEN")}
        if request["path"].startswith("/recordings/"):
            return {"status": 404, "body": {"error_code": "NOT_FOUND", "detail": "没有这条录音"}}
        body = request["body"]
        key = body.get("delivery_id")
        delivery = self.deliveries.get(key)
        if (not delivery or request["method"] != "POST" or request["path"] != f"/v1/deliveries/{key}/ack"
                or body != {k: delivery[k] for k in ("delivery_id", "manifest_version", "target")}):
            return {"status": 409, "body": error("DELIVERY_MISMATCH")}
        self.confirmed.setdefault(key, f"receipt-{3 + len(self.confirmed):02d}")
        return {"status": 200, "body": {**body, "receipt_id": self.confirmed[key]}}


class Handoff(unittest.TestCase):
    def test_only_the_original_run_and_approved_input_can_be_delivered(self):
        x = examples("run")
        self.assertEqual(verified_deliveries(x), {"delivery-19", "delivery-20"})
        for name, key, bad in (("upload", "as", "other"), ("plan", "path", "/plans"),
                               ("submit", "as", "other"), ("progress", "method", "POST")):
            corrupt = examples("run")
            corrupt[name]["request"][key] = bad
            self.assertFalse(verified_deliveries(corrupt), name)
        for key, bad in (("source", {}), ("manifest_version", 2), ("run_id", "run-99")):
            corrupt = examples("run")
            corrupt["result"]["response"]["body"][key] = bad
            self.assertFalse(verified_deliveries(corrupt), key)
        x["deliveries"]["response"]["body"]["deliveries"][0]["run_id"] = "run-84"
        self.assertFalse(verified_deliveries(x))


def verified_deliveries(x):
    run = x["submit"]["response"]["body"]
    for name, method, path, status in [
        ("plan", "POST", "/v1/plans", 200), ("upload", "POST", "/v1/files", 201),
        ("submit", "POST", "/v1/runs", 202), ("progress", "GET", run["status_url"], 200),
        ("result", "GET", run["status_url"] + "/result", 200),
        ("deliveries", "GET", "/v1/deliveries", 200),
    ]:
        req = x[name]["request"]
        if (req["as"], req["method"], req["path"], x[name]["response"]["status"]) != ("beer", method, path, status):
            return set()
    result = x["result"]["response"]["body"]
    source = {"kind": "audio.file", "file_id": x["upload"]["response"]["body"]["file_id"]}
    if result.get("source") != source or result["run_id"] != run["run_id"]:
        return set()
    deliveries = x["deliveries"]["response"]["body"]["deliveries"]
    if not any(d["delivery_id"] == result["delivery_id"] and d["target"] == result["target"]
               for d in deliveries):
        return set()
    if any(d["status"] != "pending" or d["run_id"] != run["run_id"]
           or d["manifest_version"] != result["manifest_version"] for d in deliveries):
        return set()
    return {d["delivery_id"] for d in deliveries}

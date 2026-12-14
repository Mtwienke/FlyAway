import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from flyaway.api import create_app
from flyaway.config import Profile, load_config
from test_flyaway import CONFIG, FixtureProvider


class RollingProfiles(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "airports.csv").write_bytes((CONFIG / "airports.csv").read_bytes())
        (self.root / "profiles.json").write_bytes((CONFIG.parent / "docs/profiles.rolling.json").read_bytes())

    def test_midnight_moves_future_submissions_without_changing_snapshots(self):
        config, _ = load_config(self.root)
        profile = config.profiles["exchange-student"]
        moment = datetime(2026, 12, 31, 15, 59, tzinfo=UTC)
        frozen = profile.resolved(moment).model_dump_json()
        template = Profile.model_validate_json(profile.model_dump_json())
        self.assertEqual(str(template.resolved(moment + timedelta(minutes=1)).date_from), "2027-01-31")
        self.assertEqual(str(Profile.model_validate_json(frozen).date_from), "2027-01-30")
        with self.assertRaises(ValueError):
            Profile.model_validate({**json.loads(frozen), "relative_dates": {"from_days": 3, "through_days": 1}})

    def test_preflight_has_no_provider_side_effects(self):
        provider = FixtureProvider()
        with patch.dict("os.environ", TRAVELPAYOUTS_API_TOKEN=""):
            with TestClient(create_app(self.root, self.root / "demo.sqlite", provider)) as client:
                profiles = client.get("/preflight").json()["profiles"]
                self.assertEqual(profiles["exchange-student"]["plans"]["mock"]["planned"], 54)
                self.assertTrue(profiles["exchange-student"]["warnings"])
                self.assertIn("Missing TRAVELPAYOUTS", profiles["cached-discovery"]["warnings"][0])
                self.assertEqual(client.get("/jobs").json(), [])
                provider.search.assert_not_awaited()

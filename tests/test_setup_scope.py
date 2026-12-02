import unittest

from calltable.hub import profile_to_dict
from calltable.profiles import Profile


class SetupScopeTests(unittest.TestCase):
    def test_only_the_named_step_is_skipped_for_a_direct_command(self):
        profile = Profile.from_dict({
            "setup": ["prepare-shared", "prepare-web"],
            "setup_skip_for": {"prepare-web": [["dotnet", "test"], ["lake", "build"]]},
        }, "demo@host")
        for command in (["dotnet", "test", "Example"], ["lake", "build"]):
            self.assertEqual(["prepare-shared"], profile_to_dict(profile, command)["setup"])
        for command in ([], ["bash", "-c", "dotnet test && pnpm test"], ["pnpm", "test"], ["dotnet", "testing"]):
            self.assertEqual(profile.setup, profile_to_dict(profile, command)["setup"])

    def test_rejects_empty_prefix_and_unknown_setup_step(self):
        for rules in ({"prepare-web": [[]]}, {"typo": [["lake"]]}, {"prepare-web": ["dotnet"]}):
            with self.assertRaises(ValueError):
                Profile.from_dict({"setup": ["prepare-web"], "setup_skip_for": rules}, "demo@host")

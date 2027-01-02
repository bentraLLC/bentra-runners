"""env_value: how an input's value is spelled as an env var."""
import unittest

from form_values import env_value


class EnvValueTests(unittest.TestCase):
    def test_scalars(self):
        self.assertEqual(env_value("production"), "production")
        self.assertEqual(env_value(3), "3")
        self.assertEqual(env_value(True), "true")
        self.assertEqual(env_value(False), "false")

    def test_list_of_scalars_is_comma_joined(self):
        self.assertEqual(env_value(["us-east-1", "eu-west-1"]), "us-east-1,eu-west-1")
        self.assertEqual(env_value([]), "")

    def test_booleans_in_a_list_and_null(self):
        self.assertEqual(env_value([1, True, "a", False]), "1,true,a,false")
        self.assertEqual(env_value(None), "")

    def test_object_of_booleans_is_json_too(self):
        self.assertEqual(env_value({"a": True, "b": False}), '{"a":true,"b":false}')
        self.assertEqual(env_value({}), "{}")

    def test_object_is_compact_json(self):
        self.assertEqual(
            env_value({"size": 3, "labels": {"tier": "batch"}, "zones": ["a", "b"]}),
            '{"size":3,"labels":{"tier":"batch"},"zones":["a","b"]}',
        )
        self.assertEqual(env_value({"team": "data"}), '{"team":"data"}')

    def test_list_of_objects_is_compact_json(self):
        self.assertEqual(env_value([{"name": "a"}, {"name": "b"}]), '[{"name":"a"},{"name":"b"}]')
        self.assertEqual(env_value([["a", "b"], ["c"]]), '[["a","b"],["c"]]')


if __name__ == "__main__":
    unittest.main()

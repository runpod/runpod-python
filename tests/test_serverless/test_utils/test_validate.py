""" Tests for runpod.serverless.utils.validate """

import unittest
from unittest.mock import Mock

from runpod.serverless.utils import rp_validator


class TestValidator(unittest.TestCase):
    """Tests for validator"""

    def setUp(self):
        self.raw_input = {"a": 1.1, "x": 10, "y": 20, "z": 30}
        self.schema = {
            "a": {"type": float, "required": True},
            "x": {"type": int, "required": True},
            "y": {"type": int, "required": True, "default": 5},
            "z": {
                "type": int,
                "required": False,
                "default": 5,
                "constraints": Mock(return_value=True),
            },
            "w": {"type": int, "required": False, "default": 5},
        }

    def test_validate_success(self):
        """
        Tests validate
        """
        result = rp_validator.validate(self.raw_input, self.schema)

        self.assertNotIn("errors", result)
        expected_output = self.raw_input.copy()
        expected_output["w"] = self.schema["w"]["default"]
        self.assertEqual(result["validated_input"], expected_output)

    def test_validate_constraints_error(self):
        """
        Tests validate with constraints error
        """
        # Now add a constraint that the 'x' value must be less than 10
        self.schema["x"]["constraints"] = Mock(return_value=False)

        result = rp_validator.validate(self.raw_input, self.schema)

        self.assertIn("errors", result)
        self.assertIn("x does not meet the constraints.", result["errors"])

    def test_validate_missing_required_input(self):
        """
        Tests validate with missing required input
        """
        del self.raw_input["x"]
        result = rp_validator.validate(self.raw_input, self.schema)

        self.assertIn("errors", result)
        self.assertIn("x is a required input.", result["errors"])

    def test_validate_unexpected_input(self):
        """
        Tests validate with unexpected input
        """
        self.raw_input["unexpected"] = "unexpected"
        result = rp_validator.validate(self.raw_input, self.schema)

        self.assertIn("errors", result)
        self.assertIn(
            "Unexpected input. unexpected is not a valid input option.",
            result["errors"],
        )

    def test_validate_missing_default(self):
        """
        Tests validate with missing default
        """
        del self.schema["w"]["default"]
        result = rp_validator.validate(self.raw_input, self.schema)

        self.assertIn("errors", result)
        self.assertIn("Schema error, missing default value for w.", result["errors"])

    def test_validate_invalid_type(self):
        """
        Tests validate with invalid type
        """
        self.raw_input["x"] = "invalid"
        result = rp_validator.validate(self.raw_input, self.schema)

        self.assertIn("errors", result)
        self.assertIn(
            "x should be <class 'int'> type, not <class 'str'>.", result["errors"]
        )

    def test_validate_missing_required_input_with_constraints(self):
        """
        A missing required input is reported without calling its constraints
        """
        schema = {
            "steps": {"type": int, "required": True, "constraints": lambda x: x > 0}
        }

        result = rp_validator.validate({}, schema)

        self.assertEqual(result, {"errors": ["steps is a required input."]})

    def test_validate_missing_default_with_constraints(self):
        """
        An optional input with no default is reported without calling its constraints
        """
        schema = {
            "steps": {"type": int, "required": False, "constraints": lambda x: x > 0}
        }

        result = rp_validator.validate({}, schema)

        self.assertEqual(
            result, {"errors": ["Schema error, missing default value for steps."]}
        )

    def test_validate_invalid_type_with_constraints(self):
        """
        A value of the wrong type is reported without calling the constraints
        """
        for value in ("20", None, [20]):
            with self.subTest(value=value):
                constraints = Mock(side_effect=lambda x: x > 0)
                schema = {
                    "steps": {"type": int, "required": True, "constraints": constraints}
                }

                result = rp_validator.validate({"steps": value}, schema)

                self.assertEqual(
                    result,
                    {
                        "errors": [
                            f"steps should be <class 'int'> type, not {type(value)}."
                        ]
                    },
                )
                constraints.assert_not_called()

    def test_validate_constraints_receive_valid_value(self):
        """
        Constraints still run on a value of the declared type
        """
        schema = {
            "steps": {"type": int, "required": True, "constraints": lambda x: x > 0}
        }

        self.assertEqual(
            rp_validator.validate({"steps": 20}, schema),
            {"validated_input": {"steps": 20}},
        )
        self.assertEqual(
            rp_validator.validate({"steps": 0}, schema),
            {"errors": ["steps does not meet the constraints."]},
        )

    def test_validate_constraints_apply_when_default_is_set(self):
        """
        Constraints are enforced on an optional input that has a default
        """
        schema = {
            "steps": {
                "type": int,
                "required": False,
                "default": 10,
                "constraints": lambda x: 0 < x <= 100,
            }
        }

        self.assertEqual(
            rp_validator.validate({"steps": 5000}, schema),
            {"errors": ["steps does not meet the constraints."]},
        )
        self.assertEqual(
            rp_validator.validate({"steps": 50}, schema),
            {"validated_input": {"steps": 50}},
        )
        self.assertEqual(
            rp_validator.validate({}, schema), {"validated_input": {"steps": 10}}
        )

    def test_validate_default_of_other_type_skips_constraints(self):
        """
        A None default is accepted and is not passed to the constraints
        """
        schema = {
            "prompt": {
                "type": str,
                "required": False,
                "default": None,
                "constraints": lambda x: len(x) < 5,
            }
        }

        for raw_input in ({}, {"prompt": None}):
            with self.subTest(raw_input=raw_input):
                self.assertEqual(
                    rp_validator.validate(raw_input, schema),
                    {"validated_input": {"prompt": None}},
                )
        self.assertEqual(
            rp_validator.validate({"prompt": "too long"}, schema),
            {"errors": ["prompt does not meet the constraints."]},
        )

    def test_validate_rules_not_dict(self):
        """
        Tests validate with rules not dict
        """
        result = rp_validator.validate(self.raw_input, {"x": "not dict"})
        self.assertIn("errors", result)

    def test_validate_simple_input(self):
        """
        Tests validate with simple input
        """
        result = rp_validator.validate(
            {"my_input": None}, {"my_input": {"type": str, "required": True}}
        )
        self.assertIn("errors", result)

    def test_validate_none_type(self):
        """
        Tests validate with None type
        """
        result = rp_validator.validate(
            {"my_input": None}, {"my_input": {"type": type(None), "required": True}}
        )
        self.assertNotIn("errors", result)


if __name__ == "__main__":
    unittest.main()

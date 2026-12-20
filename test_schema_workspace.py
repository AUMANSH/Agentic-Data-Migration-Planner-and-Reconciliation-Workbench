import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from main import app
from schema_workspace import _generate
from schemas import AgentMigrationPlan, FieldMapping

SOURCE = {"type":"object","properties":{"VendorCode":{"type":"string"},"NetCents":{"type":"integer"}},"required":["VendorCode"]}
TARGET = {"type":"object","properties":{"supplier_code":{"type":"string"},"net_amount":{"type":"number"},"currency":{"type":"string"}},"required":["supplier_code","currency"]}
PLAN = AgentMigrationPlan(
    mappings=[FieldMapping(source_field="VendorCode",target_field="supplier_code",confidence="High",reasoning="Equivalent identifier")],
    incompatible_fields=[],missing_target_fields=[],risks=[],clarification_questions=[],summary="Review the draft.")

class SchemaWorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.env = patch.dict(os.environ, {"VERCEL":"0","GEMINI_API_KEY":""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.client.close)

    def suggest(self, source):
        return self.client.post("/api/workspace/suggest-target",json={"source":source})

    def plan(self, consent=True):
        return self.client.post("/api/workspace/generate-plan",json={"source":SOURCE,"target":TARGET,"send_to_gemini":consent})

    def test_page_is_blank_and_available_without_gemini(self):
        response = self.client.get("/workspace")
        self.assertEqual(response.status_code,200)
        self.assertIn("Suggest target schema",response.text)
        self.assertNotIn("Alice Smith",response.text)
        self.assertEqual(self.client.get("/").status_code,200)

    def test_suggestion_preserves_types_and_required_fields(self):
        result = self.suggest(SOURCE)
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.json()["properties"],{"vendor_code":{"type":"string"},"net_cents":{"type":"integer"}})
        self.assertEqual(result.json()["required"],["vendor_code"])

    def test_collisions_do_not_drop_columns(self):
        schema = {"properties":{"VendorName":{"type":"string"},"vendor_name":{"type":"string"}},"required":["vendor_name"]}
        self.assertEqual(self.suggest(schema).json()["required"],["vendor_name_2"])

    def test_malformed_schema_is_rejected(self):
        x = self.suggest({"properties":{"id":{"type":"array"}}})
        self.assertEqual(x.status_code,422)
        y = self.suggest({"properties":{"id":{"type":"integer"}},"required":["missing"]})
        self.assertEqual(y.status_code,422)

    def test_oversize_requests_are_rejected(self):
        res = self.client.post("/api/workspace/suggest-target",content=b"x"*65537,headers={"content-type":"application/json"})
        self.assertEqual(res.status_code,413)

    def test_consent_is_required_and_no_key_is_a_clear_error(self):
        self.assertEqual(self.plan(False).status_code,422)
        self.assertEqual(self.plan().status_code,503)

    @patch("schema_workspace._generate",return_value=PLAN)
    @patch.dict(os.environ,{"GEMINI_API_KEY":"test-only"})
    def test_user_schemas_pass_through_and_unmapped_required_reported(self, generator):
        result = self.plan()
        self.assertEqual(result.status_code,200)
        generator.assert_called_once_with(SOURCE,TARGET,"test-only")
        self.assertEqual(result.json()["unmapped_required"],["currency"])
        self.assertEqual(result.json()["status"],"draft")

    @patch.dict(os.environ,{"GEMINI_API_KEY":"test-only"})
    def test_unknown_mappings_are_not_accepted(self):
        bad = PLAN.model_copy(update={"mappings":[PLAN.mappings[0].model_copy(update={"source_field":"missing"})]})
        with patch("schema_workspace._generate",return_value=bad):
            self.assertEqual(self.plan().status_code,502)

    @patch.dict(os.environ,{"VERCEL":"1","VERCEL_ENV":"production"})
    def test_public_deployment_cannot_use_workspace(self):
        self.assertEqual(self.client.get("/workspace").status_code,404)
        self.assertEqual(self.plan().status_code,404)

    def test_legacy_gemini_route_refuses_production_before_client_creation(self):
        with patch.dict(os.environ, {"VERCEL":"1","VERCEL_ENV":"production","GEMINI_API_KEY":"test-only"}):
            with patch("google.genai.Client") as client:
                response = self.client.post("/api/plan/generate")
                self.assertEqual(response.status_code,403)
                client.assert_not_called()

    def test_legacy_gemini_route_with_missing_host_environment_defaults_to_blocked(self):
        with patch.dict(os.environ, {"VERCEL":"1","VERCEL_ENV":"","GEMINI_API_KEY":"test-only"}):
            self.assertEqual(self.client.post("/api/plan/generate").status_code,403)

    def test_preview_still_serves_workspace_with_no_key(self):
        with patch.dict(os.environ, {"VERCEL":"1","VERCEL_ENV":"preview","GEMINI_API_KEY":""}):
            self.assertEqual(self.client.get("/workspace").status_code,200)
            self.assertEqual(self.plan().status_code,503)

    def test_sdk_call_uses_schema_metadata_only(self):
        with patch("google.genai.Client") as factory:
            gen = factory.return_value.__enter__.return_value.models.generate_content
            gen.return_value.text = PLAN.model_dump_json()
            self.assertEqual(_generate(SOURCE,TARGET,"test-only"),PLAN)
            kwargs=gen.call_args.kwargs
            self.assertIn("NetCents",kwargs["contents"])
            self.assertIn("supplier_code",kwargs["contents"])
            self.assertNotIn("Alice Smith",kwargs["contents"])
            self.assertTrue(kwargs["config"].automatic_function_calling.disable)

if __name__=="__main__":
    unittest.main()

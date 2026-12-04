"""Graph edits and diagram memory belong to the signed-in owner."""
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.entity_design import router
from backend.database import (
    Base, Company, EntityDesign, EntityRelationDesign, File, FileInterpretation, InterpretationTemplate, JournalEntry,
    Period, RawRecord, User, get_db,
)
from backend.services import design_memory
from backend.services.auth_service import create_access_token
from backend.services.file_interpretation import layout_signature


class GraphScopeTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(engine)
        with self.sessions() as db:
            owner = User(email="owner@example.test", name="Owner", password_hash="unused")
            other = User(email="other@example.test", name="Other", password_hash="unused")
            period = Period(company=Company(name="Shop", owner=owner))
            file = File(filename="legacy.csv", file_type="unknown", period=period)
            db.add_all([file, other])
            db.flush()
            self.owner = owner.id
            self.other = other.id
            self.period_id = period.id
            self.file_id = file.id
            db.add(RawRecord(file_id=file.id, row_number=0, raw_data={"M17": 10.0}))
            node = EntityDesign(period_id=period.id, entity_key="Sale", source_file_id=file.id)
            edge = EntityRelationDesign(period_id=period.id, from_key="Sale", to_key="Sale", label="links_to")
            db.add_all([node, edge])
            db.flush()
            self.node_id, self.edge_id = node.id, edge.id
            self.owner_headers = {"Authorization": "Bearer " + create_access_token(owner.id, owner.email)}
            self.other_headers = {"Authorization": "Bearer " + create_access_token(other.id, other.email)}
            db.commit()

        def test_db():
            with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router, prefix="/api/design")
        app.dependency_overrides[get_db] = test_db
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.enterContext(patch("backend.services.entity_designer.ANTHROPIC_API_KEY", ""))

    def test_all_graph_actions_require_ownership(self):
        prefix = "/api/design"
        period = f"{prefix}/{self.period_id}"
        actions = [
            ("GET", period, None), ("POST", period + "/run", None), ("POST", period + "/approve", None),
            ("PATCH", f"{prefix}/entity/{self.node_id}", {"objective": "Changed"}),
            ("POST", period + "/relation", {"from_key": "Sale", "to_key": "Sale"}),
            ("DELETE", f"{prefix}/relation/{self.edge_id}", None),
        ]
        for method, path, body in actions:
            for headers, status in (({}, 401), (self.other_headers, 404)):
                with self.subTest(method=method, path=path, status=status):
                    result = self.client.request(method, path, headers=headers, json=body)
                    self.assertEqual(result.status_code, status, result.text)
        with self.sessions() as db:
            self.assertIsNotNone(db.get(EntityRelationDesign, self.edge_id))
            self.assertIsNone(db.get(FileInterpretation, self.file_id))

    def test_owner_can_edit_a_diagram_node_and_relation(self):
        prefix = "/api/design"
        response = self.client.get(f"{prefix}/{self.period_id}", headers=self.owner_headers)
        self.assertEqual(response.status_code, 200, response.text)
        updated = self.client.patch(f"{prefix}/entity/{self.node_id}", headers=self.owner_headers,
                                    json={"objective": "Check the posted cash receipt"})
        self.assertEqual(updated.status_code, 200, updated.text)
        relation = self.client.post(f"{prefix}/{self.period_id}/relation", headers=self.owner_headers,
                                    json={"from_key": "Sale", "to_key": "Sale", "label": "references"})
        self.assertEqual(relation.status_code, 200, relation.text)
        deleted = self.client.delete(f"{prefix}/relation/{relation.json()['id']}", headers=self.owner_headers)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        with self.sessions() as db:
            self.assertEqual(db.get(EntityDesign, self.node_id).objective, "Check the posted cash receipt")
            self.assertIsNone(db.get(FileInterpretation, self.file_id))

    def test_legacy_redesign_can_propose_but_diagram_approval_cannot_post(self):
        base = f"/api/design/{self.period_id}"
        response = self.client.post(base + "/run", headers=self.owner_headers)
        self.assertEqual(response.status_code, 200, response.text)
        with self.sessions() as db:
            meaning = db.get(FileInterpretation, self.file_id)
            self.assertEqual((meaning.status, meaning.version), ("proposed", 1))
        approved = self.client.post(base + "/approve", headers=self.owner_headers)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["scope"], "diagram")
        self.assertEqual(approved.json()["pending_file_ids"], [self.file_id])
        with self.sessions() as db:
            meaning = db.get(FileInterpretation, self.file_id)
            self.assertEqual((meaning.status, meaning.version), ("proposed", 1))
            self.assertEqual(db.query(JournalEntry).count(), 0)
            meaning.status, meaning.version = "approved", 2
            corrected = {"record_kind": "custom", "entity_key": "Dispatch", "description": "Warehouse dispatch",
                         "fields": [{"source_column": "M17", "attribute": "cases", "description": "Cases sent", "role": None}]}
            meaning.payload = corrected
            db.commit()
        refreshed = self.client.post(base + "/run", headers=self.owner_headers)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        graph = refreshed.json()["design"]
        dispatch = next(node for node in graph["nodes"] if node["id"] == "Dispatch")
        self.assertEqual(dispatch["attrs"][0]["k"], "cases")
        self.assertEqual(dispatch["interpretation_files"][0]["version"], 2)
        self.assertNotIn("UnresolvedRow", {node["id"] for node in graph["nodes"]})
        with self.sessions() as db:
            result = db.get(FileInterpretation, self.file_id)
            self.assertEqual((result.status, result.version, result.payload), ("approved", 2, corrected))

    def test_redesign_uses_a_trusted_company_layout_without_a_new_model_call(self):
        meaning = {"record_kind": "custom", "entity_key": "Dispatch", "description": "Dispatch row",
                   "fields": [{"source_column": "M17", "attribute": "cases", "description": "Cases", "role": None}]}
        with self.sessions() as db:
            file = db.get(File, self.file_id)
            db.add(InterpretationTemplate(company_id=file.period.company_id, signature=layout_signature(file, ["M17"]),
                                          payload=meaning, auto_apply=True))
            db.commit()
        with patch("backend.api.entity_design.design_from_file") as designer:
            result = self.client.post(f"/api/design/{self.period_id}/run", headers=self.owner_headers)
            designer.assert_not_called()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["memory_hits"], 1)
        with self.sessions() as db:
            saved = db.get(FileInterpretation, self.file_id)
            self.assertEqual((saved.payload, saved.status), (meaning, "approved"))

    def test_memory_has_no_foreign_or_unowned_fallback(self):
        with self.sessions() as db:
            design_memory.remember(db, "sales", ["M17"], {"private": "other"}, self.other)
            design_memory.remember(db, "sales", ["M17"], {"private": "unowned"})
            self.assertIsNone(design_memory.lookup(db, "sales", ["M17"], self.owner))
            self.assertIsNone(design_memory.lookup(db, "sales", ["M17"]))
            self.assertEqual(design_memory.stats(db, self.owner)["entries"], 0)
            self.assertEqual(design_memory.stats(db)["entries"], 0)
            design_memory.remember(db, "sales", ["M17"], {"private": "own"}, self.owner)
            self.assertEqual(design_memory.lookup(db, "sales", ["M17"], self.owner)["payload"], {"private": "own"})

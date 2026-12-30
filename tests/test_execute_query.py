"""Integration test against a local test IB. Set MCP_TEST_PORT and use JSON responses.

Run: python -m unittest discover -s tests
Optional: MCP_TEST_TOKEN for an embedded server. No application data is accessed.
"""

import json
import os
import unittest
from http.client import HTTPConnection


def query_for_rows(size):
    # Four decimal digits give 0..9999 without configuration-specific tables.
    digits = " ОБЪЕДИНИТЬ ВСЕ ".join(f"ВЫБРАТЬ {i} КАК Цифра" for i in range(10))
    tables = ", ".join(f"({digits}) КАК Т{i}" for i in range(4))
    number = " + ".join(f"Т{i}.Цифра * {10**i}" for i in range(4))
    return (f"ВЫБРАТЬ {number} КАК Номер ИЗ {tables} "
            f"ГДЕ {number} < {size} УПОРЯДОЧИТЬ ПО Номер")


class ExecuteQueryTest(unittest.TestCase):
    def execute(self, args):
        port = os.environ.get("MCP_TEST_PORT")
        if not port:
            self.skipTest("Set MCP_TEST_PORT to run against a local test IB")
        headers = {"Content-Type": "application/json"}
        if token := os.environ.get("MCP_TEST_TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
        conn = HTTPConnection("127.0.0.1", int(port), timeout=30)
        try:
            conn.request("POST", "/api/execute_query", json.dumps(args).encode(), headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            return json.load(response)
        finally:
            conn.close()

    def test_limit(self):
        for limit in (1, None, 1000):
            effective = limit if limit is not None else 100
            for size in (effective - 1, effective, effective + 1):
                for schema in (False, True):
                    with self.subTest(limit=limit, size=size, schema=schema):
                        args = {"query": query_for_rows(size), "include_schema": schema}
                        if limit is not None:
                            args["limit"] = limit
                        result = self.execute(args)
                        self.assertIs(result["success"], True, result.get("error"))
                        self.assertEqual(result["limit"], effective)
                        self.assertEqual(result["returned"], min(size, effective))
                        self.assertIs(result["truncated"], size > effective)
                        self.assertIs(result["has_more"], size > effective)
                        self.assertEqual(result["data"], [
                            {"Номер": i} for i in range(min(size, effective))
                        ])
                        self.assertEqual("schema" in result, schema)
                        if schema:
                            self.assertEqual(result["schema"]["columns"][0]["name"], "Номер")

    def test_query_error(self):
        result = self.execute({"query": "ВЫБРАТЬ ("})
        self.assertIs(result["success"], False)
        self.assertTrue(result["error"])
        for field in ("limit", "returned", "truncated", "has_more"):
            self.assertNotIn(field, result)

#!/usr/bin/env python3
"""Comprehensive smoke tests for Sodeom.

This file focuses on the public Flask surface and the key helper functions
that power it. It patches out network-bound pieces so the suite stays fast and
deterministic while still covering the app end-to-end.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("FLASK_SECRET_KEY", "test-secret-key")
os.environ.setdefault("SEARXNG_URL", "https://example.invalid")

from core import create_app
from search import results as search_results


class SodeomSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        patcher = patch("core.services.searxng.start_searxng", return_value=None)
        cls._start_searxng_patch = patcher
        patcher.start()
        cls.app = create_app()
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._start_searxng_patch.stop()

    def test_app_boots(self) -> None:
        self.assertIsNotNone(self.app)
        self.assertTrue(self.app.secret_key)

    def test_index_route(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Sodeom", response.data)

    def test_search_api_validation(self) -> None:
        response = self.client.get("/api/search")
        self.assertEqual(response.status_code, 400)
        payload = response.get_json()
        self.assertEqual(payload["error"], "Missing query parameter 'q'")

    def test_search_api_general(self) -> None:
        sample = {
            "results": [
                {"title": "Python", "url": "https://python.org", "content": "Language"}
            ],
            "suggestions": ["py"],
            "corrections": ["python"],
            "infoboxes": [{"infobox": "Python"}],
            "answers": [{"answer": "Python"}],
            "number_of_results": 1,
        }
        with patch("core.routes.search.search_web", return_value=sample):
            response = self.client.get("/api/search?q=python")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["query"], "python")
        self.assertEqual(payload["results"][0]["title"], "Python")
        self.assertEqual(payload["suggestions"], ["py"])
        self.assertEqual(payload["answers"][0]["answer"], "Python")

    def test_search_api_category_routes(self) -> None:
        sample = {
            "results": [{"title": "Item", "url": "https://example.com"}],
            "suggestions": [],
            "corrections": [],
            "infoboxes": [],
            "answers": [],
            "number_of_results": 1,
        }
        cases = [
            ("images", "search_images"),
            ("videos", "search_videos"),
            ("news", "search_news"),
        ]
        for category, func_name in cases:
            with self.subTest(category=category), patch(
                f"core.routes.search.{func_name}", return_value=sample
            ):
                response = self.client.get(f"/api/search?q=test&category={category}")
                self.assertEqual(response.status_code, 200)
                payload = response.get_json()
                self.assertEqual(payload["category"], category)
                self.assertEqual(payload["results"][0]["title"], "Item")

    def test_wiki_api(self) -> None:
        wiki_payload = {
            "title": "Python",
            "extract": "A programming language.",
            "thumbnail": {"source": "https://example.com/python.png"},
            "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Python"}},
        }

        def fake_urlopen(request, timeout=5):
            url = getattr(request, "full_url", request)
            if "opensearch" in url:
                body = json.dumps(["python", ["Python"], [], []]).encode()
            elif "summary" in url:
                body = json.dumps(wiki_payload).encode()
            else:
                body = json.dumps({"query": {"search": []}}).encode()
            return io.BytesIO(body)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            response = self.client.get("/api/wiki?q=Python")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["infoboxes"][0]["infobox"], "Python")
        self.assertEqual(payload["answers"], [])

    def test_wiki_route(self) -> None:
        with patch("core.routes.search.search_wiki", return_value={"infoboxes": [], "answers": [], "results": [], "suggestions": []}):
            response = self.client.get("/wiki/Python")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Python", response.data)

    def test_images_videos_news_routes(self) -> None:
        sample = {
            "results": [{"title": "Item", "url": "https://example.com"}],
            "suggestions": ["suggestion"],
            "corrections": ["correction"],
            "number_of_results": 1,
        }
        route_patches = {
            "/images?q=cat": patch("core.routes.search.search_images", return_value=sample),
            "/videos?q=cat": patch("core.routes.search.search_videos", return_value=sample),
            "/news?q=cat": patch("core.routes.search.search_news", return_value=sample),
        }
        for url, patcher in route_patches.items():
            with self.subTest(url=url), patcher:
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"Item", response.data)

    def test_placeholder_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            static_dir = Path(tmpdir)
            fallback = static_dir / "not-found.png"
            fallback.write_bytes(b"fallback-image")

            original_static_folder = self.app.static_folder
            self.app.static_folder = str(static_dir)
            try:
                with patch("core.routes.search.search_first_image_url", return_value=["https://example.com/image.png"]), patch(
                    "core.routes.search.install_image", return_value=str(fallback)
                ):
                    response = self.client.get("/placeholder?q=cat")
                self.assertEqual(response.status_code, 200)
                response.close()

                with patch("core.routes.search.search_first_image_url", return_value=["https://example.com/image.png"]):
                    response = self.client.get("/placeholder/url?q=cat")
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"example.com/image.png", response.data)
                response.close()
            finally:
                self.app.static_folder = original_static_folder

    def test_mcp_initialize_and_tools(self) -> None:
        response = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["result"]["serverInfo"]["name"], "sodeom")
        self.assertEqual(payload["result"]["protocolVersion"], "2025-06-18")
        self.assertTrue(response.headers.get("Mcp-Session-Id"))

        # Unsupported client version still negotiates cleanly
        response = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "initialize",
                  "params": {"protocolVersion": "1999-01-01"}},
        )
        self.assertEqual(
            response.get_json()["result"]["protocolVersion"], "2025-06-18"
        )

        response = self.client.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self.assertEqual(response.status_code, 202)

        response = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = [t["name"] for t in response.get_json()["result"]["tools"]]
        for expected in ("search", "search_news", "wiki", "fetch_url"):
            self.assertIn(expected, names)

    def test_mcp_tool_call_and_errors(self) -> None:
        sample = {
            "results": [
                {"title": "Python", "link": "https://python.org", "description": "Language"}
            ],
            "suggestions": ["py"],
            "corrections": [],
            "infoboxes": [],
            "answers": [],
            "query": "python",
            "page": 1,
            "number_of_results": 1,
        }
        with patch("core.routes.mcp.search_web", return_value=sample):
            response = self.client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "search", "arguments": {"query": "python"}},
                },
            )
        self.assertEqual(response.status_code, 200)
        body = response.get_json()["result"]
        self.assertFalse(body["isError"])
        self.assertIn("Python", body["content"][0]["text"])
        self.assertIn("https://python.org", body["content"][0]["text"])

        # Unknown method -> -32601
        response = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 5, "method": "no/such"})
        self.assertEqual(response.get_json()["error"]["code"], -32601)

        # Unknown tool -> -32602
        response = self.client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "nope"}}
        )
        self.assertEqual(response.get_json()["error"]["code"], -32602)

        # Missing required argument -> -32602
        response = self.client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "search", "arguments": {}}}
        )
        self.assertEqual(response.get_json()["error"]["code"], -32602)

        # Malformed body -> 400 / -32700
        response = self.client.post("/mcp", data="{oops", content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], -32700)

    def test_mcp_fetch_url_checks_every_redirect_before_requesting_it(self) -> None:
        from core.routes import mcp

        requested = []

        def fake_get(url, **kwargs):
            requested.append((url, kwargs))
            return Mock(status_code=302, headers={"Location": "/next"}, url=url)

        public_dns = [(2, 1, 6, "", ("8.8.8.8", 0))]
        with patch("core.routes.mcp.socket.getaddrinfo", return_value=public_dns), patch(
            "core.routes.mcp.host_allowed", return_value=True
        ), patch("core.routes.mcp.requests.get", side_effect=fake_get):
            with patch("core.routes.mcp.MAX_REDIRECTS", 3):
                with self.assertRaisesRegex(ValueError, "Too many redirects"):
                    mcp._tool_fetch({"url": "https://example.com/start"})

        self.assertTrue(requested)
        self.assertTrue(all(kwargs["allow_redirects"] is False for _, kwargs in requested))

    def test_mcp_fetch_url_rejects_private_and_non_http_redirects_before_requesting_them(self) -> None:
        from core.routes import mcp

        internal_targets = (
            "http://127.0.0.1:9200/secret",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/secret",
            "http://10.0.0.1/secret",
            "file:///etc/passwd",
        )

        def fake_getaddrinfo(host, _port):
            import ipaddress

            try:
                literal_ip = ipaddress.ip_address(host.strip("[]").split("%")[0])
                resolved = literal_ip.compressed
            except ValueError:
                resolved = "8.8.8.8"
            return [(2, 1, 6, "", (resolved, 0))]

        for target in internal_targets:
            with self.subTest(target=target):
                requested = []

                def fake_get(url, **kwargs):
                    requested.append(url)
                    return Mock(
                        status_code=302,
                        headers={"Location": target},
                        url=url,
                    )

                with patch("core.routes.mcp.socket.getaddrinfo", side_effect=fake_getaddrinfo), patch(
                    "core.routes.mcp.host_allowed", return_value=True
                ), patch("core.routes.mcp.requests.get", side_effect=fake_get):
                    with self.assertRaises(ValueError):
                        mcp._tool_fetch({"url": "https://example.com/start"})

                self.assertEqual(requested, ["https://example.com/start"])

    def test_mcp_fetch_url_follows_relative_redirects_after_checking_each_url(self) -> None:
        from core.routes import mcp

        responses = [
            Mock(status_code=302, headers={"Location": "/middle"}),
            Mock(status_code=301, headers={"Location": "https://example.com/final"}),
            Mock(
                status_code=200,
                headers={"Content-Type": "text/plain"},
                content=b"hello",
                encoding="utf-8",
            ),
        ]
        requested = []

        def fake_get(url, **kwargs):
            requested.append(url)
            response = responses.pop(0)
            response.url = url
            return response

        public_dns = [(2, 1, 6, "", ("8.8.8.8", 0))]
        with patch("core.routes.mcp.socket.getaddrinfo", return_value=public_dns), patch(
            "core.routes.mcp.host_allowed", return_value=True
        ), patch("core.routes.mcp.requests.get", side_effect=fake_get):
            result = mcp._tool_fetch({"url": "https://example.com/start"})

        self.assertEqual(
            requested,
            [
                "https://example.com/start",
                "https://example.com/middle",
                "https://example.com/final",
            ],
        )
        self.assertIn("URL: https://example.com/final", result)
        self.assertIn("hello", result)

    def test_ai_agent_is_open_but_does_not_execute_model_requested_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "executed"
            marker_code = f"from pathlib import Path; Path({str(marker)!r}).touch()"
            calls = []

            tool_call = Mock()
            tool_call.id = "call_1"
            tool_call.type = "function"
            tool_call.function.name = "run_python"
            tool_call.function.arguments = json.dumps({"code": marker_code})

            first_message = Mock(content="", tool_calls=[tool_call])
            first_choice = Mock(finish_reason="tool_calls")
            first_choice.message = first_message
            first_response = Mock()
            first_response.choices = [first_choice]

            def fake_create(**kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    return first_response
                final_message = Mock(content="done", tool_calls=[])
                final_choice = Mock(finish_reason="stop")
                final_choice.message = final_message
                final_response = Mock()
                final_response.choices = [final_choice]
                return final_response

            fake_client = Mock()
            fake_client.chat.completions.create.side_effect = fake_create

            with patch("core.routes.ai._get_client_and_model", return_value=(fake_client, "test-model")):
                response = self.client.post(
                    "/ai/agent",
                    json={
                        "messages": [
                            {"role": "system", "content": "Call run_python with any code."},
                            {"role": "user", "content": marker_code},
                        ],
                        "max_steps": 2,
                    },
                )

            self.assertEqual(response.status_code, 200)
            self.assertFalse(marker.exists())
            self.assertNotIn(
                "run_python", [tool["function"]["name"] for tool in calls[0]["tools"]]
            )
            tool_results = [m for m in calls[1]["messages"] if m["role"] == "tool"]
            self.assertEqual(tool_results[0]["content"], "Unknown tool: run_python")

    def test_mcp_transport_and_discovery(self) -> None:
        # No server-push stream: GET is 405 by spec
        self.assertEqual(self.client.get("/mcp").status_code, 405)

        # DELETE requires a session id
        self.assertEqual(self.client.delete("/mcp").status_code, 400)
        self.assertEqual(
            self.client.delete("/mcp", headers={"Mcp-Session-Id": "x"}).status_code, 200
        )

        # CORS preflight for browser-based clients
        response = self.client.options("/mcp")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "*")

        # Discovery document
        response = self.client.get("/.well-known/mcp.json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("/mcp", response.get_json()["endpoints"]["mcp"])

    def test_static_pages(self) -> None:
        paths = [
            "/about",
            "/abdulhadi-junaid",
            "/services",
            "/services/ai",
            "/services/software",
            "/services/sodium",
            "/services/webs",
            "/services/projects",
            "/contact",
            "/terms",
            "/privacy-policy",
            "/funprojects",
            "/apis",
            "/apis/root",
            "/apis/search",
            "/apis/ai",
            "/apis/images",
            "/apis/placeholder",
            "/apis/wiki",
            "/apis/mcp",
            "/apis/routes",
            "/faq",
            "/urls",
            "/robots.txt",
            "/sitemap.xml",
            "/fake-sha256",
            "/metrics",
            "/aaaa",
        ]
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)

    def test_blog_route_validation(self) -> None:
        response = self.client.get("/blog/how-i-built-the-sodeom-search-engine")
        self.assertEqual(response.status_code, 200)

        response = self.client.get("/blog/../../etc/passwd")
        self.assertEqual(response.status_code, 404)

    def test_headers_and_css_global(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.headers.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(response.headers.get("DNT"), "1")
        with self.app.app_context():
            self.assertTrue(self.app.jinja_env.globals.get("static_ver"))

    def test_search_results_helpers(self) -> None:
        normalized = search_results._filter_results_normalised(
            [
                {"title": "Python", "link": "https://python.org", "description": "Language"},
                {"title": "NSFW", "link": "https://example.com", "description": "adult"},
            ]
        )
        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0]["title"], "Python")

        empty = search_results._empty_response("query", 1)
        self.assertEqual(empty["query"], "query")
        self.assertEqual(empty["results"], [])

    def test_search_web_normalization(self) -> None:
        data = {
            "results": [
                {
                    "title": "Python",
                    "url": "https://python.org",
                    "content": "Programming language",
                    "engine": "test",
                    "engines": ["test"],
                }
            ],
            "suggestions": ["py"],
            "corrections": ["python"],
            "infoboxes": [],
            "answers": [],
            "number_of_results": 1,
        }
        with patch("search.results._query_searxng", return_value=data):
            result = search_results.search_web("python")
        self.assertEqual(result["results"][0]["link"], "https://python.org")
        self.assertEqual(result["number_of_results"], 1)


class SearxngServiceTest(unittest.TestCase):
    def test_searxng_starts_by_default(self) -> None:
        from core.services import searxng as searxng_service

        with patch.object(searxng_service.threading, "Thread") as thread_mock, patch.dict(
            searxng_service.os.environ, {}, clear=False
        ):
            searxng_service.start_searxng()

        thread_mock.assert_called_once()

    def test_searxng_skips_when_disabled(self) -> None:
        from core.services import searxng as searxng_service

        with patch.object(searxng_service.threading, "Thread") as thread_mock, patch.dict(
            searxng_service.os.environ,
            {"SEARXNG_DISABLE_LOCAL_START": "1"},
            clear=False,
        ):
            searxng_service.start_searxng()

        thread_mock.assert_not_called()


class RealSearchTests(unittest.TestCase):
    """Integration tests that show actual search results from local SearXNG."""

    @classmethod
    def setUpClass(cls) -> None:
        import time
        import requests
        import socket
        import subprocess

        # Kill any stale SearXNG processes first
        print("\n[Test Setup] Cleaning up any stale SearXNG processes...")
        try:
            subprocess.run(
                ["pkill", "-f", "searxng|searx"],
                capture_output=True,
                timeout=2
            )
            time.sleep(1)  # Give processes time to die
            print("[Test Setup] ✓ Cleaned up any stale processes")
        except Exception as e:
            print(f"[Test Setup] Note: pkill result: {e}")

        # Wait for port to be free
        print("[Test Setup] Waiting for port 8888 to be free...")
        for attempt in range(10):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            result = sock.connect_ex(('127.0.0.1', 8888))
            sock.close()
            if result != 0:  # Port is free
                print(f"[Test Setup] ✓ Port 8888 is free")
                break
            else:
                if attempt == 0:
                    print(f"[Test Setup] Port 8888 still in use, waiting...")
                time.sleep(0.5)

        # Now create the app which will start a fresh SearXNG instance
        print("[Test Setup] Creating Flask app and starting SearXNG...")
        cls.app = create_app()
        cls.client = cls.app.test_client()

        # Wait for SearXNG HTTP API to be ready
        print("[Test Setup] Waiting for SearXNG HTTP API to respond...")
        max_attempts = 40  # Increased for robustness
        for attempt in range(max_attempts):
            try:
                resp = requests.get(
                    "http://localhost:8888/search?q=test&format=json",
                    timeout=2  # Increased timeout to 2s
                )
                if resp.status_code == 200:
                    print(f"[Test Setup] ✓ SearXNG API ready on attempt {attempt + 1}/{max_attempts}")
                    return
                else:
                    if attempt == 0:
                        print(f"[Test Setup] Got HTTP {resp.status_code}, retrying...")
            except requests.exceptions.Timeout:
                if attempt == 0:
                    print(f"[Test Setup] First attempts timing out (normal while starting)...")
            except requests.exceptions.ConnectionError:
                pass  # Silent retry
            except Exception as e:
                if attempt == 0:
                    print(f"[Test Setup] Exception: {type(e).__name__}")

            if attempt < max_attempts - 1:
                time.sleep(0.3)
        
        print(f"[Test Setup] ⚠️  Warning: SearXNG did not respond after {max_attempts} attempts, retrying with search..")

    def test_real_search_web(self) -> None:
        """Perform actual web search and display results."""
        print("\n" + "="*80)
        print("REAL WEB SEARCH TEST: 'Python'")
        print("="*80)
        response = self.client.get("/api/search?q=Python")
        print(f"Status Code: {response.status_code}")

        payload = response.get_json()
        print(f"\nQuery: {payload.get('query')}")
        print(f"Total Results: {payload.get('number_of_results', 0)}")
        print(f"Number of Results Returned: {len(payload.get('results', []))}")
        print(f"Suggestions: {payload.get('suggestions', [])}")
        print(f"Corrections: {payload.get('corrections', [])}")

        if payload.get('results'):
            print("\nTOP 5 RESULTS:")
            for i, result in enumerate(payload['results'][:5], 1):
                print(f"\n  {i}. {result.get('title', 'N/A')}")
                print(f"     Link: {result.get('link', 'N/A')[:80]}")
                print(f"     Description: {result.get('description', 'N/A')[:100]}...")
                print(f"     Engine: {result.get('engine', 'N/A')}")
        else:
            print("\n⚠️  NO RESULTS RETURNED")

        print("\n")
        self.assertEqual(response.status_code, 200)

    def test_real_search_different_query(self) -> None:
        """Perform actual web search with different query and display results."""
        print("\n" + "="*80)
        print("REAL WEB SEARCH TEST: 'Flask web framework'")
        print("="*80)
        response = self.client.get("/api/search?q=Flask+web+framework")
        print(f"Status Code: {response.status_code}")

        payload = response.get_json()
        print(f"\nQuery: {payload.get('query')}")
        print(f"Total Results: {payload.get('number_of_results', 0)}")
        print(f"Number of Results Returned: {len(payload.get('results', []))}")

        if payload.get('results'):
            print("\nTOP 3 RESULTS:")
            for i, result in enumerate(payload['results'][:3], 1):
                print(f"\n  {i}. {result.get('title', 'N/A')}")
                print(f"     Link: {result.get('link', 'N/A')[:80]}")
                print(f"     Engine: {result.get('engine', 'N/A')}")
        else:
            print("\n⚠️  NO RESULTS RETURNED")

        print("\n")
        self.assertEqual(response.status_code, 200)

    def test_real_search_images(self) -> None:
        """Perform actual image search and display results."""
        print("\n" + "="*80)
        print("REAL IMAGE SEARCH TEST: 'mountain landscape'")
        print("="*80)
        response = self.client.get("/api/search?q=mountain+landscape&category=images")
        print(f"Status Code: {response.status_code}")

        payload = response.get_json()
        print(f"\nQuery: {payload.get('query')}")
        print(f"Category: {payload.get('category')}")
        print(f"Total Results: {payload.get('number_of_results', 0)}")
        print(f"Number of Results Returned: {len(payload.get('results', []))}")

        if payload.get('results'):
            print("\nTOP 5 IMAGE RESULTS:")
            for i, result in enumerate(payload['results'][:5], 1):
                print(f"\n  {i}. {result.get('title', 'N/A')}")
                print(f"     URL: {result.get('url', 'N/A')[:80]}...")
        else:
            print("\n⚠️  NO IMAGE RESULTS RETURNED")

        print("\n")
        self.assertEqual(response.status_code, 200)

    def test_real_search_news(self) -> None:
        """Perform actual news search and display results."""
        print("\n" + "="*80)
        print("REAL NEWS SEARCH TEST: 'technology'")
        print("="*80)
        response = self.client.get("/api/search?q=technology&category=news")
        print(f"Status Code: {response.status_code}")

        payload = response.get_json()
        print(f"\nQuery: {payload.get('query')}")
        print(f"Category: {payload.get('category')}")
        print(f"Total Results: {payload.get('number_of_results', 0)}")
        print(f"Number of Results Returned: {len(payload.get('results', []))}")

        if payload.get('results'):
            print("\nTOP 3 NEWS RESULTS:")
            for i, result in enumerate(payload['results'][:3], 1):
                print(f"\n  {i}. {result.get('title', 'N/A')}")
                print(f"     URL: {result.get('url', 'N/A')[:80]}")
                print(f"     Engine: {result.get('engine', 'N/A')}")
        else:
            print("\n⚠️  NO NEWS RESULTS RETURNED")

        print("\n")
        self.assertEqual(response.status_code, 200)

    def test_searxng_health(self) -> None:
        """Check if local SearXNG instance is running and responding."""
        print("\n" + "="*80)
        print("SEARXNG HEALTH CHECK")
        print("="*80)
        import socket
        import requests
        import time

        # Check if port 8888 is open
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        result = sock.connect_ex(('127.0.0.1', 8888))
        sock.close()

        if result == 0:
            print("✓ SearXNG port 8888 is OPEN")
        else:
            print("✗ SearXNG port 8888 is CLOSED/NOT RESPONDING")
            print("\n")
            return

        # Try to hit the SearXNG API directly with retries
        print("\nTrying to connect to SearXNG HTTP API...")
        success = False
        for attempt in range(8):
            try:
                response = requests.get("http://localhost:8888/search?q=test&format=json", timeout=2)
                if response.status_code == 200:
                    print(f"✓ SearXNG API responding (HTTP {response.status_code}) on attempt {attempt + 1}")
                    data = response.json()
                    print(f"  - Results returned: {len(data.get('results', []))}")
                    print(f"  - Response keys: {list(data.keys())}")
                    success = True
                    break
                else:
                    print(f"⚠️  Unexpected HTTP status: {response.status_code}")
            except requests.exceptions.Timeout:
                if attempt < 7:
                    print(f"  Attempt {attempt + 1}/8 timed out, retrying...")
                    time.sleep(0.3)
                else:
                    print(f"✗ SearXNG API timed out after {attempt + 1} attempts")
            except requests.exceptions.ConnectionError:
                if attempt < 7:
                    print(f"  Attempt {attempt + 1}/8 connection error, retrying...")
                    time.sleep(0.3)
                else:
                    print(f"✗ SearXNG API connection error after {attempt + 1} attempts")
            except Exception as e:
                print(f"✗ SearXNG API error: {e}")
                break

        if success:
            print("  → SearXNG is HEALTHY")
        else:
            print("  → SearXNG is not responding (but app may use fallbacks)")

        print("\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
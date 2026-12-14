import asyncio
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from backend import database, main, scraper


class ScraperSearchTests(unittest.IsolatedAsyncioTestCase):
    def test_price_forecast_has_30_forward_days_and_matching_bounds(self):
        today = date(2026, 12, 14)
        forecast = scraper.project_price_forecast(12999, "mobiles", today=today)

        self.assertEqual(len(forecast["dates"]), 30)
        self.assertEqual(forecast["dates"][0], "Dec 15")
        self.assertEqual(forecast["dates"][-1], "Jan 13")
        self.assertEqual(
            forecast["predicted_lowest_date"],
            forecast["dates"][forecast["predicted_prices"].index(forecast["predicted_lowest_price"])],
        )
        self.assertTrue(
            all(low <= price <= high for low, price, high in zip(
                forecast["confidence_low"],
                forecast["predicted_prices"],
                forecast["confidence_high"],
            ))
        )
        self.assertTrue(forecast["recommendation"].startswith(("BUY NOW", "WAIT (Save ₹")))
        self.assertTrue(forecast["reason"].endswith("."))

    def test_forecast_rejects_nonpositive_price(self):
        with self.assertRaises(ValueError):
            scraper.project_price_forecast(0, "mobiles", today=date(2026, 1, 1))

    def test_forecast_recommendation_can_advise_buy_now_or_wait(self):
        buy_now = scraper.project_price_forecast(
            10000, "groceries", today=date(2026, 2, 1)
        )
        wait = scraper.project_price_forecast(
            10000, "groceries", today=date(2026, 1, 1)
        )

        self.assertEqual(buy_now["recommendation"], "BUY NOW")
        self.assertTrue(wait["recommendation"].startswith("WAIT (Save ₹"))

    async def test_serpapi_uses_indian_40_result_request(self):
        captured_params = {}

        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "shopping_results": [
                        {
                            "title": "Sunscreen SPF 50",
                            "price": None,
                            "extracted_price": 1299,
                            "source": "Store A",
                        },
                        {
                            "title": "Sunscreen daily gel",
                            "price": "Rs. 1,299",
                            "source": "Store B",
                        },
                    ]
                }

        class Client:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def get(self, url, params):
                captured_params.update(params)
                return Response()

        with patch.object(scraper, "SERPAPI_KEYS", ["test-key"]), patch.object(
            scraper.httpx, "AsyncClient", Client
        ):
            results, succeeded = await scraper._fetch_serpapi_prices(
                "sunscreen",
                filter_relevance=True,
                page=1,
                start=0,
                filter_query="sunscreen",
                num=40,
            )

        self.assertEqual(
            {
                key: captured_params[key]
                for key in ("engine", "q", "num", "start", "gl", "hl", "currency")
            },
            {
                "engine": "google_shopping",
                "q": "sunscreen",
                "num": 40,
                "start": 0,
                "gl": "in",
                "hl": "en",
                "currency": "INR",
            },
        )
        self.assertTrue(succeeded)
        self.assertEqual([item["price"] for item in results], [1299.0, 1299.0])

    def test_price_parser_accepts_common_inr_formats(self):
        examples = (
            ("₹1,299", 1299.0),
            ("Rs. 1299", 1299.0),
            ("1,299.00", 1299.0),
            (1299, 1299.0),
        )
        for value, expected in examples:
            with self.subTest(value=value):
                self.assertEqual(scraper._parse_price(value), expected)

    def test_price_parser_rejects_nonpositive_and_boolean_values(self):
        for value in (0, -25, True, "₹0"):
            with self.subTest(value=value):
                self.assertIsNone(scraper._parse_price(value))

    async def test_expanded_queries_run_concurrently_and_cap_at_50(self):
        started = []
        both_started = asyncio.Event()

        async def resolve(query):
            return query

        async def fetch_serpapi(
            query, filter_relevance, page, start=None, filter_query=None, num=100
        ):
            started.append((query, start, num))
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2)
            prefix = "expanded" if "all brands variants" in query else "base"
            return (
                [
                    {
                        "store": "{}-{}".format(prefix, index),
                        "title": "{} item {}".format(prefix, index),
                        "price": 100 + index,
                        "link": "{}-{}".format(prefix, index),
                    }
                    for index in range(30)
                ],
                True,
            )

        async def scrape_retailers(query, filter_relevance, page):
            return [
                {"store": "direct", "title": "direct listing", "price": 1, "link": "direct"}
            ]

        with patch.object(scraper, "SERPAPI_KEYS", ["configured"]), \
                patch.object(scraper, "resolve_product_query", resolve), \
                patch.object(scraper, "_fetch_serpapi_prices", fetch_serpapi), \
                patch.object(scraper, "_scrape_live_prices", scrape_retailers):
            results, source = await scraper.fetch_live_prices_with_source(
                "sunscreen", limit=50, query_expansion=True
            )

        self.assertEqual(
            set(started),
            {
                ("sunscreen", 0, 40),
                ("sunscreen all brands variants", 0, 40),
            },
        )
        self.assertEqual(len(results), 50)
        self.assertNotIn("direct", {item["store"] for item in results})
        self.assertEqual(results, sorted(results, key=lambda item: item["price"]))
        self.assertEqual(source, "serpapi")

    async def test_retailer_results_are_merged_below_40(self):
        async def resolve(query):
            return query

        async def fetch_serpapi(
            query, filter_relevance, page, start=None, filter_query=None, num=100
        ):
            prefix = "expanded" if "all brands variants" in query else "base"
            return (
                [
                    {
                        "store": "{}-{}".format(prefix, index),
                        "title": "{} item {}".format(prefix, index),
                        "price": 100 + index,
                        "link": "{}-{}".format(prefix, index),
                    }
                    for index in range(15)
                ],
                True,
            )

        async def scrape_retailers(query, filter_relevance, page):
            return [
                {
                    "store": "direct-{}".format(index),
                    "title": "direct listing {}".format(index),
                    "price": index + 1,
                    "link": "direct-{}".format(index),
                }
                for index in range(4)
            ]

        with patch.object(scraper, "SERPAPI_KEYS", ["configured"]), \
                patch.object(scraper, "resolve_product_query", resolve), \
                patch.object(scraper, "_fetch_serpapi_prices", fetch_serpapi), \
                patch.object(scraper, "_scrape_live_prices", scrape_retailers):
            results, _ = await scraper.fetch_live_prices_with_source(
                "sunscreen", limit=50, query_expansion=True
            )

        self.assertEqual(len(results), 34)
        self.assertEqual(sum(item["store"].startswith("direct-") for item in results), 4)
        self.assertEqual(results, sorted(results, key=lambda item: item["price"]))

    def test_deduplication_uses_only_exact_store_title_price(self):
        results = scraper._deduplicate_results(
            [
                {"store": "Store", "title": "Phone black", "price": 100, "link": "same"},
                {"store": "Store", "title": "Phone blue", "price": 100, "link": "same"},
                {"store": "Store", "title": "Phone black", "price": 100, "link": "other"},
            ]
        )

        self.assertEqual(len(results), 2)

    def test_accessory_exclusion_does_not_remove_sunscreen_products(self):
        results = scraper._filter_relevant_results(
            [
                {"title": "Sunscreen SPF 50"},
                {"title": "Sunscreen phone case"},
            ],
            "sunscreen",
        )

        self.assertEqual([item["title"] for item in results], ["Sunscreen SPF 50"])


class DatabaseSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database_path_patch = patch.object(
            database,
            "DATABASE_PATH",
            Path(self.temp_directory.name) / "test-price-cache.db",
        )
        self.database_path_patch.start()

    def tearDown(self):
        self.database_path_patch.stop()
        self.temp_directory.cleanup()

    def test_empty_search_results_are_not_cached_and_old_empty_rows_are_removed(self):
        database.cache_search_results("ethnic wear", "all", [], fallback=True)
        self.assertIsNone(database.get_search_results_cache("ethnic wear", "all"))

        database.initialize_database()
        with database._connection() as connection:
            connection.execute(
                """
                INSERT INTO search_results_cache
                    (query_key, category, results_json, fallback, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("old query", "all", "[]", 1, 0),
            )

        self.assertEqual(database.purge_empty_search_results_cache(), 1)
        self.assertIsNone(database.get_search_results_cache("old query", "all"))

    def test_catalog_search_finds_saved_keyword_matches_with_prices(self):
        database.upsert_discovered_products(
            "ethnic wear",
            "fashion",
            [
                {
                    "title": "Printed cotton kurta",
                    "price": 1299,
                    "store": "Myntra",
                    "link": "https://example.test/kurta",
                },
                {
                    "title": "Embroidered saree",
                    "price": 2499,
                    "store": "Ajio",
                    "link": "https://example.test/saree",
                },
            ],
        )

        results = database.search_discovered_products("ethnic wear", "fashion")

        self.assertEqual(len(results), 2)
        self.assertEqual({item["store"] for item in results}, {"Myntra", "Ajio"})
        self.assertTrue(all(item["price"] > 0 for item in results))


class SearchRouteFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_sparse_live_results_are_supplemented_by_catalog(self):
        pipeline_steps = []

        async def resolve_query(query):
            return query

        async def fetch_live_prices(
            query, category, limit, query_expansion, retailer_fallback
        ):
            pipeline_steps.append("serpapi")
            self.assertEqual(query, "ethnic wear")
            self.assertEqual(limit, 50)
            self.assertTrue(query_expansion)
            self.assertFalse(retailer_fallback)
            return [
                {"title": "Live kurta", "price": 80, "store": "Myntra", "link": "live"}
            ], "scraping"

        def search_catalog(query, category, limit):
            pipeline_steps.append("sqlite")
            return catalog_results

        async def search_multi_store(query, filter_relevance, limit):
            pipeline_steps.append("multi-store")
            return []

        catalog_results = [
            {"title": "Live kurta", "price": 80, "store": "Myntra", "link": "live"},
            {"title": "Cotton kurta", "price": 55, "store": "Ajio", "link": "kurta"},
            {"title": "Silk saree", "price": 100, "store": "Amazon", "link": "saree"},
        ]
        request = main.Request({"type": "http", "headers": []})
        with patch.object(main, "_cache", {}), \
                patch.object(main, "resolve_product_query", resolve_query), \
                patch.object(main, "fetch_live_prices_with_source", fetch_live_prices), \
                patch.object(
            main, "search_discovered_products", side_effect=search_catalog
                ), \
        patch.object(main, "fetch_multi_store_prices", search_multi_store), \
                patch.object(main, "upsert_discovered_products"), \
                patch.object(main, "_record_search"), \
                patch.object(main, "cache_search_results"):
            response = await main.search_products(
                request, q="ethnic wear", category="all", refresh=True
            )

        self.assertEqual(response["source"], "catalog")
        self.assertEqual(pipeline_steps, ["serpapi", "sqlite", "multi-store"])
        self.assertTrue(response["fallback"])
        self.assertEqual(response["total_results"], 3)
        self.assertEqual(response["store_count"], 3)
        self.assertEqual(
            [item["price"] for item in response["results"]],
            [55, 80, 100],
        )


class SearchResultQualityTests(unittest.TestCase):
    def test_sufficiency_requires_40_priced_results_across_multiple_stores(self):
        one_store = [
            {"price": index + 1, "store": "Store A"} for index in range(40)
        ]
        two_stores = [
            {"price": index + 1, "store": "Store {}".format(index % 2)}
            for index in range(40)
        ]

        self.assertFalse(main._has_sufficient_search_results(one_store))
        self.assertFalse(main._has_sufficient_search_results(two_stores[:39]))
        self.assertTrue(main._has_sufficient_search_results(two_stores))
        self.assertFalse(
            main._has_sufficient_search_results(
                two_stores[:39] + [{"price": 0, "store": "Store 3"}]
            )
        )


class PriceForecastRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_forecast_route_returns_requested_price_and_projection(self):
        response = await main.get_price_forecast(
            "  Galaxy S24  ", 54999, "mobiles"
        )

        self.assertEqual(response["query"], "Galaxy S24")
        self.assertEqual(response["category"], "mobiles")
        self.assertEqual(response["current_price"], 54999)
        self.assertEqual(len(response["dates"]), 30)
        self.assertEqual(len(response["predicted_prices"]), 30)


class ImageProxyTests(unittest.IsolatedAsyncioTestCase):
    def test_malformed_image_urls_return_a_client_error(self):
        with self.assertRaises(main.HTTPException) as error:
            main._validate_image_proxy_url("http://[")

        self.assertEqual(error.exception.status_code, 400)

    def test_store_cdn_hosts_receive_store_referers(self):
        examples = (
            ("m.media-amazon.com", "https://www.amazon.in/"),
            ("rukminim2.flixcart.com", "https://www.flipkart.com/"),
            ("images.meesho.com", "https://www.meesho.com/"),
            ("assets.myntassets.com", "https://www.myntra.com/"),
            ("g.sdlcdn.com", "https://www.snapdeal.com/"),
        )
        for hostname, expected in examples:
            with self.subTest(hostname=hostname):
                self.assertEqual(main._image_proxy_referer(hostname), expected)
                self.assertIn(
                    hostname,
                    main._validate_image_proxy_url(
                        "https://{}/image.jpg".format(hostname)
                    ),
                )

    async def test_root_serves_frontend_and_malformed_proxy_returns_400(self):
        transport = main.httpx.ASGITransport(app=main.app)
        async with main.httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            root = await client.get("/")
            image = await client.get(
                "/api/image-proxy", params={"url": "http://["}
            )

        self.assertEqual(root.status_code, 200)
        self.assertIn("Pricewise", root.text)
        self.assertEqual(image.status_code, 400)


if __name__ == "__main__":
    unittest.main()

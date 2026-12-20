import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from engine import collect, fetch


@patch("engine.fetch.requests.get")
class XSources(unittest.TestCase):
    def test_configuration_and_credential_isolation(self, get):
        cfg = {"search_queries": {"twitter": ["news"]}, "twitter_accounts": ["editor"]}
        env = {"TWITTERAPIO_KEY": "old", "TOPIC_WATCH_X_PROVIDER": "blipbird"}
        collect.collect(Mock(), cfg, env)
        get.assert_not_called()
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"tweets": []}
        collect.collect(Mock(), cfg, {**env, "BLIPBIRD_API_KEY": "new"})
        self.assertEqual(get.call_count, 2)
        search, timeline = get.call_args_list
        self.assertEqual(search.args[0], "https://api.blipbird.com/twitter/tweet/advanced_search")
        self.assertEqual(search.kwargs["params"], {"query": "news", "queryType": "Latest"})
        self.assertEqual(timeline.args[0], "https://api.blipbird.com/twitter/user/last_tweets")
        self.assertEqual(timeline.kwargs["params"], {"userName": "editor"})
        for call in get.call_args_list:
            self.assertEqual(call.kwargs["headers"], {"x-api-key": "new"})
            self.assertFalse(call.kwargs["allow_redirects"])

    def test_nested_timeline_one_page(self, get):
        tweet = {"id": "42", "text": "report", "author": {"userName": "editor"},
                 "createdAt": datetime.now(timezone.utc).strftime("%a %b %d %H:%M:%S %z %Y")}
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"data": {"tweets": [tweet]}, "has_next_page": True}
        items = fetch.fetch_twitter_timeline("editor", Mock(), "new", blipbird=True)
        self.assertEqual(items[0]["url"], "https://x.com/editor/status/42")
        self.assertEqual(get.call_count, 1)

    def test_http_failure_has_no_second_request(self, get):
        get.return_value.status_code = 429
        self.assertEqual(fetch.fetch_twitter_search("news", Mock(), "new", blipbird=True), [])
        get.assert_called_once()

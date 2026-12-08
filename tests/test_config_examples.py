from __future__ import annotations

import unittest
from pathlib import Path

from paper_digest.config import FeishuWebhookConfig, load_config


class ConfigExamplesTests(unittest.TestCase):
    def test_feishu_lm_arxiv_example_loads_as_single_digest_delivery(self) -> None:
        config = load_config(Path("examples/feishu-lm-arxiv.toml"))

        self.assertEqual(config.timezone, "Asia/Shanghai")
        self.assertEqual(
            [feed.name for feed in config.feeds],
            [
                "LLM",
                "LLM Agents",
                "Agent/Coding Benchmarks",
                "SWE",
                "Terminal-Bench",
            ],
        )
        self.assertEqual(config.feeds[0].source, "arxiv")
        self.assertIn("multi-agent", config.feeds[0].exclude_keywords)
        self.assertEqual(config.feeds[1].name, "LLM Agents")
        self.assertEqual(config.feeds[1].source, "arxiv")
        self.assertIn("cs.MA", config.feeds[1].categories)
        self.assertIn("agent framework", config.feeds[1].keywords)
        self.assertIn("coding agent", config.feeds[1].exclude_keywords)
        self.assertEqual(config.feeds[2].source, "arxiv")
        self.assertIn("cs.SE", config.feeds[2].categories)
        self.assertIn("coding agent benchmark", config.feeds[2].keywords)
        self.assertIn("LiveCodeBench", config.feeds[2].keywords)
        self.assertIn("SWE-bench", config.feeds[2].exclude_keywords)
        self.assertEqual(config.feeds[3].source, "arxiv")
        self.assertIn("cs.SE", config.feeds[3].categories)
        self.assertIn("SWE-bench", config.feeds[3].keywords)
        self.assertIn("agent harness", config.feeds[3].keywords)
        self.assertIn("IDE agent", config.feeds[3].keywords)
        self.assertEqual(config.feeds[4].source, "arxiv")
        self.assertIn("cs.SE", config.feeds[4].categories)
        self.assertIn("terminal agent", config.feeds[4].keywords)
        for feed in config.feeds:
            self.assertIn("security", feed.exclude_keywords)
            self.assertIn("prompt injection", feed.exclude_keywords)
        self.assertEqual(config.digest.template, "zh_daily_brief")
        self.assertIsNone(config.analysis)
        self.assertIsNotNone(config.translation)
        assert config.translation is not None
        self.assertEqual(config.translation.provider, "argos")
        self.assertEqual(config.translation.max_papers, 32)
        self.assertEqual(config.translation.max_summary_chars, 600)
        self.assertFalse(config.translation.fail_on_error)
        self.assertEqual(len(config.deliveries), 1)

        delivery = config.deliveries[0]
        self.assertIsInstance(delivery, FeishuWebhookConfig)
        self.assertEqual(delivery.target, "digest")
        self.assertEqual(delivery.focus_target, "digest")
        self.assertEqual(delivery.action_target, "digest")
        self.assertFalse(delivery.action_only)

    def test_agent_coverage_example_enables_three_topics_and_source_kinds(self) -> None:
        config = load_config(Path("examples/agent-coverage.toml"))

        self.assertEqual(config.timezone, "Asia/Shanghai")
        names = [feed.name for feed in config.feeds]
        self.assertEqual(
            names,
            [
                "LLM Agents",
                "Coding Agents",
                "Agent/Coding Benchmarks",
                "LLM Agents (OpenAlex)",
                "Coding Agents (OpenAlex)",
                "Agent/Coding Benchmarks (OpenAlex)",
                "LLM Agents (lab blogs)",
                "Coding Agents (lab blogs)",
                "Agent/Coding Benchmarks (lab blogs)",
                "LLM Agents (GitHub releases)",
                "Coding Agents (GitHub releases)",
                "Agent/Coding Benchmarks (GitHub releases)",
            ],
        )
        self.assertEqual(
            [feed.source for feed in config.feeds[:3]],
            ["arxiv", "arxiv", "arxiv"],
        )
        self.assertTrue(all(feed.source == "openalex" for feed in config.feeds[3:6]))
        blog_feeds = config.feeds[6:9]
        self.assertTrue(all(feed.source == "rss" for feed in blog_feeds))
        self.assertEqual(blog_feeds[0].feed_urls, blog_feeds[1].feed_urls)
        self.assertEqual(blog_feeds[1].feed_urls, blog_feeds[2].feed_urls)
        self.assertIn("https://openai.com/news/rss.xml", blog_feeds[0].feed_urls)
        self.assertIn("https://deepmind.google/blog/rss.xml", blog_feeds[0].feed_urls)
        self.assertIn(
            "https://www.microsoft.com/en-us/research/blog/feed/",
            blog_feeds[0].feed_urls,
        )
        self.assertIn("https://mistral.ai/news/rss", blog_feeds[0].feed_urls)
        self.assertIn(
            "https://qwenlm.github.io/blog/index.xml", blog_feeds[0].feed_urls
        )
        self.assertIn(
            "https://bair.berkeley.edu/blog/feed.xml", blog_feeds[0].feed_urls
        )
        self.assertIn("https://allenai.org/rss.xml", blog_feeds[0].feed_urls)
        self.assertIn("https://crfm.stanford.edu/feed.xml", blog_feeds[0].feed_urls)
        github_feeds = config.feeds[9:]
        self.assertTrue(all(feed.source == "github" for feed in github_feeds))
        self.assertTrue(all(feed.types == ["releases"] for feed in github_feeds))
        self.assertTrue(all(feed.keywords == [] for feed in github_feeds))
        repositories = [repo for feed in github_feeds for repo in feed.repositories]
        self.assertIn("langchain-ai/langgraph", repositories)
        self.assertIn("QwenLM/Qwen-Agent", repositories)
        self.assertIn("openai/codex", repositories)
        self.assertIn("anthropics/claude-code", repositories)
        self.assertIn("MoonshotAI/kimi-cli", repositories)
        self.assertIn("SWE-bench/SWE-bench", repositories)
        self.assertIn("harbor-framework/terminal-bench", repositories)


if __name__ == "__main__":
    unittest.main()

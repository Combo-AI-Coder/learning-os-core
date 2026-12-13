"""Synthetic first-use text admission, before grants or persisted effects."""
from dataclasses import asdict
import json
import unittest
from unittest import mock

import yaml

from scripts.first_use import FirstUseIntent, FirstUseRejected, SyntheticFirstUseAuthority, _documents
from scripts.runtime_adapter import load_locator
from tests.test_runtime_broker import locator


class FirstUseInputValidationTests(unittest.TestCase):
    def test_legacy_intent_round_trip_and_host_lesson_selection(self):
        intent = FirstUseIntent("synthetic", "Prediction", "Explain conditional next-token prediction.")
        fields = json.loads(json.dumps(asdict(intent)))
        self.assertEqual(set(fields), {"topic", "title", "goal", "unit"})
        restored = FirstUseIntent(**fields)
        self.assertEqual(restored, intent)
        args = dict(stamp="2026-01-01T00:00:00Z", lineage="synthetic")
        self.assertEqual(_documents(restored, **args), _documents(intent, **args))
        other = FirstUseIntent("synthetic", "Prediction", "Compare triangles")
        with self.assertRaisesRegex(FirstUseRejected, "unsupported_lesson_goal"):
            _documents(other, **args)
        translated = FirstUseIntent("synthetic", "Langage", "Prédire la suite d’une phrase.")
        selected = mock.Mock(return_value=True)
        documents = _documents(translated, lesson_matches=selected, **args)
        selected.assert_called_once_with(translated)
        self.assertEqual(yaml.safe_load(documents[1][1])["goal"]["purpose"]["value"], translated.goal)
        with self.assertRaises(TypeError):
            FirstUseIntent(**fields, lesson_matches=True)

    def test_default_lesson_rejects_negated_or_excluded_goals(self):
        for goal in (
            "I want to learn geometry, not next-token prediction.",
            "Do not teach me how to predict the next word.",
            "Don't explain next-token prediction.",
            "I don't want a lesson on next-token prediction.",
            "Skip geometry and do not teach me next-token prediction.",
            "Without learning how to predict the next token, teach me geometry.",
            "Skip next-word prediction.",
            "Avoid teaching me next-token prediction.",
            "Do not explain how language models predict the next word.",
            "Do not give me a lesson on next-token prediction.",
            "I am not interested in studying next-token prediction.",
            "不要给我讲模型如何预测下一个 token。",
            "我不想要学习下一个词预测。",
            "下一个词预测不要。",
            "不要教我如何预测下一个词。",
            "不要解释下一个词预测。",
            "不要学下一个词预测。",
            "下一个 token 预测不要讲。",
            "不写代码，也不要解释下一个 token 的概率分布。",
            "Do not cover: next-token prediction",
            "我不喜欢下一个 token 预测，讲讲代数。",
            "I don’t want to learn next token prediction.",
            "Teach probability instead of next-token prediction.",
            "Skip next-token prediction and explain geometry.",
            "Next-token prediction is not my goal.",
            "我不要学习下一个词预测，我要学三角函数。",
            "跳过下一个 token 的概率分布，先学代数。",
            "我不想学如何预测下一个词元。",
            "下一个词预测不是我的目标。",
            "下一个字预测不感兴趣，只讲词法分析。",
            "Compare triangle angles.",
        ):
            with self.subTest(goal=goal), self.assertRaisesRegex(FirstUseRejected, "unsupported_lesson_goal"):
                _documents(FirstUseIntent("synthetic", "Prediction", goal), stamp="synthetic", lineage="synthetic")

    def test_default_lesson_accepts_explicit_goals_in_context_and_preserves_original_text(self):
        for goal in (
            "Understand next-token prediction and tokens/context through two examples.",
            "Explain the probability distribution of the next token.",
            "Explain the probabilities for the next word.",
            "Explain why next-token prediction is not always correct.",
            "I want to understand the distribution over next tokens.",
            "下一个词预测不是推理，解释其中差别。",
            "预测下个词",
            "How does a language model predict its next token?",
            "Explain next‑token prediction without code.",
            "Not geometry, teach me how to predict the next word.",
            "Skip geometry and teach me next-token prediction.",
            "Without code explain next-token prediction.",
            "Exclude algebra and teach me how to predict the next word.",
            "No formulas please explain next-word prediction.",
            "跳过几何，给我讲下一个 token 预测。",
            "排除几何但要学习下一个词预测。",
            "不写代码讲解下一个词预测。",
            "不要写代码讲解下一个词预测。",
            "下一个词预测不用写代码。",
            "I don't know how to predict the next token.",
            "理解大语言模型如何预测下一个 token",
            "了解下一个 token 的概率分布",
            "我想学习下一词预测。",
            "不是三角函数，而是如何预测下一个单词。",
            "我想了解下一个词元的预测。",
        ):
            with self.subTest(goal=goal):
                intent = FirstUseIntent("synthetic", "Prediction", goal)
                documents = _documents(intent, stamp="synthetic", lineage="synthetic")
                self.assertEqual(yaml.safe_load(documents[1][1])["goal"]["purpose"]["value"], goal)

    def test_json_surrogate_intents_return_stable_rejection(self):
        for field in ('title', 'goal'):
            for escape in ('\\ud800', '\\udfff', 'before\\ud800after'):
                data = dict(topic='synthetic', title='Title', goal='Goal')
                data[field] = json.loads('"' + escape + '"')
                with self.subTest(field=field, escape=escape):
                    with self.assertRaises(FirstUseRejected) as caught:
                        FirstUseIntent(**data)
                    self.assertEqual('invalid_intent', caught.exception.code)

    def test_json_surrogate_receivers_are_rejected_before_grant(self):
        intent = FirstUseIntent('synthetic', 'Title', 'Goal')
        for field in ('principal', 'surface'):
            for escape in ('\\ud800', '\\udfff', 'before\\ud800after'):
                authority = SyntheticFirstUseAuthority()
                arguments = dict(principal='synthetic', surface='fixture', operation_id='first',
                                 intent=intent, locator=locator())
                arguments[field] = json.loads('"' + escape + '"')
                with self.subTest(field=field, escape=escape):
                    with mock.patch('scripts.first_use.load_locator', wraps=load_locator) as load:
                        with self.assertRaises(FirstUseRejected) as caught:
                            authority.authorize(**arguments)
                        self.assertEqual('invalid_receiver', caught.exception.code)
                        load.assert_not_called()
                    self.assertEqual({}, authority._grants)
                    self.assertEqual({}, authority._sessions)

    def test_existing_receiver_character_and_intent_validation_are_preserved(self):
        intent = FirstUseIntent('synthetic', 'Title', 'Goal')
        for field in ('principal', 'surface'):
            for value in ('', 'x' * 129, None, 42):
                authority = SyntheticFirstUseAuthority()
                args = dict(principal='fixture', surface='fixture', operation_id='first',
                            intent=intent, locator=locator())
                args[field] = value
                with self.subTest(field=field, value=value):
                    with self.assertRaises(FirstUseRejected) as caught:
                        authority.authorize(**args)
                    self.assertEqual('invalid_receiver', caught.exception.code)
                    self.assertEqual({}, authority._grants)
        authority = SyntheticFirstUseAuthority()
        receiver = authority.authorize(principal='界' * 128, surface='界' * 128,
                                       operation_id='first', intent=intent, locator=locator())
        authority.revoke(receiver)
        for field in ('title', 'goal'):
            for value in ('', '  ', None, 42):
                args = dict(topic='synthetic', title='Title', goal='Goal')
                args[field] = value
                with self.subTest(field=field, value=value):
                    with self.assertRaises(FirstUseRejected) as caught:
                        FirstUseIntent(**args)
                    self.assertEqual('invalid_intent', caught.exception.code)

    def test_valid_unicode_and_existing_byte_limit_are_preserved(self):
        emoji = json.loads('"\\ud83d\\ude00"')
        intent = FirstUseIntent('synthetic', emoji * 1024, '理解模型')
        self.assertEqual(4096, len(intent.title.encode('utf-8')))
        with self.assertRaises(FirstUseRejected) as caught:
            FirstUseIntent('synthetic', emoji * 1024 + 'x', 'Goal')
        self.assertEqual('invalid_intent', caught.exception.code)
        authority = SyntheticFirstUseAuthority()
        receiver = authority.authorize(principal='学习者' + emoji, surface='合成界面',
                                       operation_id='first', intent=intent, locator=locator())
        binding = authority.binding(receiver)
        authority.check(receiver, binding)
        authority.revoke(receiver)
        self.assertEqual({}, authority._grants)
        self.assertEqual({}, authority._revocations)

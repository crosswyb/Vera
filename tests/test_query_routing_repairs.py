import base64
import random
import unittest
from unittest.mock import Mock

from live.source_reader import (
    PublicQueryRequired,
    Researcher,
    _is_opaque_secret_token,
    requires_web_evidence,
    restrict_public_query,
)


class QueryRoutingRepairsTest(unittest.TestCase):
    def setUp(self):
        self.search, self.model = Mock(), Mock()
        self.search.search.return_value = []
        self.engine = Researcher(self.search, self.model, choose_search=self.model.choose_search)
        self.meeting = {'data_scope': 'real', 'permissions': {'auto_search': True}}

    def test_internal_status_stays_local_with_missing_or_incorrect_intent(self):
        for title in ['我们内部系统目前支持哪些审批？', '我们项目最新进展是什么？']:
            for need in [None, 'explanation', 'internal']:
                with self.subTest(title=title, need=need):
                    q = {'title': title, 'grounding_quote': title, 'evidence_need': need, 'public_query': '审批'}
                    result = self.engine.run(self.meeting, q, lambda _: None)
                    self.assertEqual(result['evidence_status'], 'insufficient')
        self.search.search.assert_not_called()
        self.model.choose_search.assert_not_called()
        self.model.explain.assert_not_called()

    def test_current_facts_and_explicit_public_sources_still_require_search(self):
        for title in ['今年原油价格走势', 'Python 3.9 目前支持哪些版本？', '本项目用的 Python 目前还在维护吗？',
                      '本项目请核对官方文档', '最新油价是多少？']:
            with self.subTest(title=title):
                self.assertTrue(requires_web_evidence({'title': title}))
        self.assertFalse(requires_web_evidence({'title': '最新的一条讨论说了什么？'}))

    def test_explicit_search_overrides_internal_or_explanation_and_sends_only_approved_query(self):
        for need in ('internal', 'explanation', None):
            q = {'web_search_requested': True, 'evidence_need': need, 'title': '我们项目最新进展是什么？',
                 'grounding_quote': '私有客户名', 'public_query': '行业公开资料'}
            with self.subTest(need=need):
                self.engine.run(self.meeting, q, lambda _: None)
                self.search.search.assert_called_once_with('行业公开资料')
                self.search.search.reset_mock()
                with self.assertRaisesRegex(ValueError, '公开检索词'):
                    self.engine.run({'data_scope': 'synthetic'}, {**q, 'public_query': ''}, lambda _: None)
                self.search.search.assert_not_called()
        self.model.choose_search.assert_not_called()
        self.model.explain.assert_not_called()

    def test_public_evidence_cannot_verify_internal_status(self):
        quote = '公开文档只说明软件的通用能力，具体项目是否已经完成上线需要另行核对。'
        self.search.search.return_value = [{'url': 'https://fixture.invalid/doc', 'content': quote * 5}]
        self.model.answer.return_value = {'answer': quote, 'claims': [{'text': quote, 'source_id': 'source-1',
                                                                      'quote': quote}], 'uncertainty': [],
                                          'evidence_status': 'supported'}
        question = {'title': '我们内部系统目前支持哪些审批？', 'public_query': '公开审批软件功能',
                    'evidence_need': 'internal', 'web_search_requested': True}
        result = self.engine.run(self.meeting, question, lambda _: None)
        self.assertEqual(result['evidence_status'], 'insufficient')
        self.assertIn('内部原始记录', result['uncertainty'][0])
        self.assertEqual(len(result['sources']), 1)
        self.assertEqual(self.model.answer.call_args.args[1]['evidence_need'], 'mixed')

    def test_relative_period_normalization_preserves_compound_identifiers(self):
        for code in ['ISO 9001:2015', 'ISO 9001：2015', 'ISO 9001: 2015', 'ISO 9001: 2015认证',
                     'ISO/IEC 27001:2022']:
            q = {'title': '今年行业认证趋势', 'public_query': code + ' 2025年 认证', 'public_query_origin': 'model',
                 'evidence_need': 'public', 'discussion_context': [{'is_basis': True, 'text': '今年认证趋势如何？'}]}
            with self.subTest(code=code):
                self.engine.run(self.meeting, q, lambda _: None)
                self.search.search.assert_called_once_with(code + ' 认证')
                self.search.search.reset_mock()

    def test_generated_search_terms_with_transaction_amount_or_restricted_context_are_held(self):
        base = {'title': '公开技术资料', 'evidence_need': 'public', 'public_query_origin': 'model'}
        for question in ({**base, 'public_query': '设备项目 1200万元交付'},
                         {**base, 'public_query': '设备项目 公开资料', 'restricted_context': True}):
            with self.subTest(question=question), self.assertRaisesRegex(ValueError, '公开检索词'):
                self.engine.run(self.meeting, question, lambda _: None)
        self.search.search.assert_not_called()

    def test_one_meeting_grant_covers_successive_public_questions_and_rewrites(self):
        self.search.supports_multi_query = True
        for query in ('Python 异步编程 官方文档', 'SQLite 事务隔离 官方文档'):
            self.engine.run(self.meeting, {'title': query, 'evidence_need': 'public',
                'public_query_origin': 'model', 'public_query': query}, lambda _: None)
        sent = [call.args[0] for call in self.search.search.call_args_list]
        for name in ('Python', 'SQLite'):
            self.assertIn(name + ' official docs', sent)
        self.assertIn('Python 异步编程 官方文档', sent)
        self.assertIn('SQLite 事务隔离 官方文档', sent)

    def test_public_names_in_discussion_are_not_mistaken_for_encoded_or_copied_passages(self):
        for query in ('How to use the API', 'What is the best LLM for RAG', 'Kubernetes Ingress Controller',
                      'ISO/IEC 27001:2022 信息安全管理体系', 'Retrieval Augmented Generation'):
            with self.subTest(query=query):
                self.engine.run(self.meeting, {'title': '公开技术资料', 'evidence_need': 'public',
                    'public_query_origin': 'model', 'public_query': query,
                    'discussion_context': [{'text': f'请查证 {query} 的公开资料。'}]}, lambda _: None)
                self.search.search.assert_called_once_with(query)
                self.search.search.reset_mock()

    def test_sensitive_drafts_are_held_before_search_or_progress_on_both_routes(self):
        self.search.supports_multi_query = True
        progress = Mock()
        stage = Mock(progress=progress)
        base = {'title': '公开技术资料', 'evidence_need': 'public',
                'discussion_context': [{'text': '项目代号是雾杉星桥，下一轮先核对样本再通知全部合作团队。'}]}
        for query in ('雾杉星桥 行业报告', '雾 杉 星 桥 技术', '下一轮先核对样本再通知全部合作团队',
                      'U3ludGhldGljTmFtZQ==', 'U3lu dGhl dGlj TmFt ZQ==',
                      '53796e74 68657469 634e616d 65', r'\u96fe\u6749',
                      '公\u200b开材料', '１ ３８ ００１３ ８０００', 'a' * 129):
            self.model.generate_public_query.return_value = Mock(public_query=query)
            for fields in ({'public_query_origin': 'model', 'public_query': query}, {'auto_query_pending': True}):
                with self.subTest(query=query, fields=fields), self.assertRaises(PublicQueryRequired):
                    self.engine.run(self.meeting, {**base, **fields}, stage)
        self.search.search.assert_not_called()
        progress.assert_not_called()

    def test_camel_and_snake_technical_identifiers_pass_while_real_secrets_stay_blocked(self):
        public_terms = (
            'CoreAudioHardware architecture',
            'SpeechRecognition framework',
            'SpeechTranscriber macOS',
            'ThreadPoolExecutor Python',
            'IntersectionObserver MDN',
            'AVAudioSessionPort docs',
            'XMLHttpRequestHandler spec',
            'HttpsClientTransport config',
            'GraphQLSchemaBuilder guide',
            'NSXMLParserDelegate Apple',
            'GrpcClientChannel options',
            'Base64UrlEncoder RFC',
            'Python311Runtime wheels',
            'OAuth2ClientConfig OIDC',
            'SQLite3Connection WAL',
            'Http2StreamHandler spec',
            'IPv4ToIPv6Migration RFC',
            'Qwen2_5_72B_Instruct benchmark',
            'Llama_3_1_70B_Instruct_FP8 vllm',
            'SwinTransformerV2 paper',
            'TLSv1_3CipherSuite openssl',
            'httpsProxyAgentConfig nodejs',
            'ViT_B_16_Weights torchvision',
            'Ipv6NeighborDiscovery linux',
            'LibstdcAbiVersion gcc',
            'application/javascript MIME',
            'multipart/form-data boundary',
            'default ai assistant architecture',
            'result ai evaluation benchmark',
            'built ai infrastructure guide',
            'key json schema specification',
            'survey java framework comparison',
            'peak iam policy configuration',
            'rfc-specification http2',
            'nfc-controller android docs',
            'ifc-specification bim schema',
            'jina-embeddings-v3 benchmark',
            'jina-reranker-v2-base-multilingual',
            'pplx-online-llm pricing',
            'flask-sqlalchemy tutorial',
            'spark-kubernetes-operator',
            'SG.gov.singapore open api',
        )
        for query in public_terms:
            with self.subTest(allowed=query):
                self.assertFalse(restrict_public_query(query))
                self.engine.run(self.meeting, {
                    'title': '公开技术规格', 'evidence_need': 'public',
                    'public_query_origin': 'model', 'public_query': query,
                    'discussion_context': [{'text': '请查一下官方技术文档。'}],
                }, lambda _: None)
                self.search.search.assert_called_once_with(query)
                self.search.search.reset_mock()

        vendor_secrets = (
            'tv' + 'ly-' + 'a8F3k9Lp2Qx7Wm4Zn1R0',
            'pp' + 'lx-' + '9bK4mN2vQ8xL5wP1zR7t',
            'ji' + 'na_' + '4fH8kL2pQ9xM3vN7wR1z',
            'f' + 'c-' + '7mP2xK9vL4nQ8wR3zT6y',
            'gh' + 'u_' + 'AbCdEfGhIjKlMnOpQrSt12',
            'github' + '_pat_' + '11ABCDEFG0a1b2c3d4e5f6g7h8',
            'gl' + 'pat-' + 'xK9mPq2vWl7zNr4tY8',
            'h' + 'f_' + 'AbCdEfGhIjKlMnOpQrStUv',
            'xa' + 'pp-1-' + 'A0123456789-abcdef123456',
            'AK' + 'IA' + 'IOSFODNN7EXAMPLE',
            'LT' + 'AI' + '5tSyntheticKey1234',
            'ey' + 'J' + 'hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9',
            'S' + 'G.' + 'a8F3k9Lp2Qx7Wm' + '.' + '4Zn1R0bC3dF6hJ',
            's' + 'k_live_' + '4eC39HqLyjWDarjtT1zdp7dc',
            'p' + 'k_test_' + '51AbCdEfGhIjKlMnOpQrStUv',
            'r' + 'k_live_' + '9mP2xK8vL4nQ7wR3zT6yAbCd',
        )
        for secret in vendor_secrets:
            with self.subTest(manual_blocked=secret):
                self.assertTrue(restrict_public_query(secret))

        secret_queries = (
            *vendor_secrets,
            'bXktaW50' + 'ZXJuYWwtcGFzcw',
            'bXktcGFzc' + '3dvcmQtaGVyZQ',
            'YWJjZGVm' + 'Z2hpamtsbW5vcA',
            'a8F3k9Lp' + '2Qx7Wm4Zn1R0',
            'OhbVrpoi' + 'VgRV5IfL',
            'BcbfnoGM' + 'bJmTPSIA',
            '9Wvgfygw' + '2wMqZcUD',
            '5hl3MSla' + 'JCZuhciKnPkf',
            'xK9mPq2vWl7z_' + 'nR4tY8bC3dF6_' + 'hJ1kL5mN9pQ2',
        )
        for secret in secret_queries:
            self.model.generate_public_query.return_value = Mock(public_query=secret)
            for fields, err_type in (
                ({'public_query_origin': 'model', 'public_query': secret}, (PublicQueryRequired, ValueError)),
                ({'auto_query_pending': True}, PublicQueryRequired),
            ):
                with self.subTest(blocked=secret, fields=fields), self.assertRaises(err_type):
                    self.engine.run(self.meeting, {
                        'title': '公开技术规格', 'evidence_need': 'public', **fields,
                    }, lambda _: None)
        self.search.search.assert_not_called()

    def test_opaque_secret_detector_blocks_seeded_high_entropy_and_unpadded_base64(self):
        rng = random.Random(42)
        alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
        for length, min_blocked in ((16, 492), (20, 498), (24, 498), (32, 500)):
            samples = [''.join(rng.choice(alphabet) for _ in range(length)) for _ in range(500)]
            blocked = sum(_is_opaque_secret_token(s) for s in samples)
            self.assertGreaterEqual(blocked, min_blocked, f'len={length} blocked={blocked}/500')
        for nbytes, min_blocked in ((12, 492), (16, 498)):
            samples = [
                base64.urlsafe_b64encode(bytes(rng.getrandbits(8) for _ in range(nbytes))).decode().rstrip('=')
                for _ in range(500)
            ]
            blocked = sum(_is_opaque_secret_token(s) for s in samples)
            self.assertGreaterEqual(blocked, min_blocked, f'b64={nbytes}B blocked={blocked}/500')

"""Accessible English note groups remain translatable with their roles intact."""
import tempfile
import unittest
from pathlib import Path

from berean_translation.common import ContractError
from berean_translation.html import Fragment, validate_translation
from support import A, B, drive, queue, setup


class AccessibleSourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config, self.state, self.upstream, self.provider, self.git, self.engine = setup(self.root)
        # These are the two accessibility patterns used by the English archive
        # articles that discovery previously excluded from all twenty languages.
        for article_id, labels in ((A, 'note-heading'), (B, 'note-heading endnotes-heading')):
            path = f'content/articles/{article_id}.html'
            html = self.upstream.contents[path]
            note = (f'<div class="editor-notes" role="group" aria-labelledby="{labels}">'
                    '<h2 id="note-heading">Editor’s note</h2>'
                    '<p>Keep this note with its article.</p>'
                    '<h3 id="endnotes-heading">Endnotes</h3></div>')
            self.upstream.contents[path] = html.replace('</article>', note + '</article>')
        self.upstream.rebuild()

    def test_discovery_and_publication_preserve_accessible_groups(self):
        inventory = self.engine.discover()
        self.assertNotIn('source_errors', inventory)
        self.assertEqual(set(inventory['articles']), {A, B})
        queue(self.state)
        drive(self.engine, self.provider)
        articles = self.state.projection(self.config)['articles']
        self.assertEqual(len(articles), 2)
        for article in articles:
            rendered = self.state.path(article['html']).read_text()
            self.assertIn('role="group"', rendered)
            self.assertIn('aria-labelledby=', rendered)

    def test_role_and_label_references_cannot_change_in_translation(self):
        self.engine.discover()
        source = self.upstream.client.snapshot(A)
        candidate = {'html': source['html'], **{
            key: source['article'][key] for key in ('title', 'subtitle', 'section')}}
        validate_translation(source, candidate)
        for changed in ('role="note"', 'role="presentation"'):
            with self.subTest(changed=changed), self.assertRaisesRegex(ContractError, 'immutable attributes changed'):
                validate_translation(source, {**candidate, 'html': source['html'].replace('role="group"', changed)})

    def test_accessibility_role_does_not_allow_script_attributes(self):
        with self.assertRaisesRegex(ContractError, 'Forbidden or valueless HTML attribute'):
            Fragment(f'<article data-article-id="{A}"><div role="group" onclick="alert(1)">Note</div></article>', A)


if __name__ == '__main__':
    unittest.main()

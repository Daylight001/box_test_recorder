"""Static UI contract & CSP regression checks for Box Test Recorder."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / 'static'


class UiContractTests(unittest.TestCase):
    def setUp(self):
        self.index_html = (STATIC / 'index.html').read_text(encoding='utf-8')
        self.login_html = (STATIC / 'login.html').read_text(encoding='utf-8')
        self.style_css = (STATIC / 'style.css').read_text(encoding='utf-8')
        self.app_js = (STATIC / 'app.js').read_text(encoding='utf-8')

    def test_all_js_dom_ids_exist_in_index_html(self):
        html_ids = set(re.findall(r'\bid="([^"]+)"', self.index_html))
        js_ids = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", self.app_js))
        # Ignore ids dynamically rendered into innerHTML by app.js itself
        dynamic_ids = set(re.findall(r'\bid="([A-Za-z0-9_-]+)"', self.app_js))
        missing = sorted(js_ids - html_ids - dynamic_ids)
        self.assertEqual(missing, [], f'app.js references missing HTML ids: {missing}')

    def test_strict_csp_no_inline_styles_or_scripts(self):
        for name, content in (('index.html', self.index_html), ('login.html', self.login_html)):
            self.assertNotRegex(content, r'\sstyle\s*=', f'{name} must not contain inline style attributes')
            self.assertNotRegex(content, r'<style[\s>]', f'{name} must not contain inline <style> tags')
            self.assertNotRegex(content, r'<script(?![^>]*\bsrc=)[^>]*>', f'{name} must not contain inline <script> tags')
        self.assertNotRegex(self.style_css, r'url\(\s*["\']?data:', 'style.css must not use data: URIs under strict CSP')

    def test_no_transition_all(self):
        self.assertNotRegex(self.style_css, r'transition\s*:\s*all\b', 'Avoid transition: all; list explicit properties')

    def test_required_js_classes_defined_in_css(self):
        required = (
            '.kpi', '.kpi.lead', '.tag', '.tag.pass', '.tag.fail', '.tag.warn',
            '.record-row', '.record-link', '.notice.error', '.job.failed',
            '.evidence-card', '.evidence-category-filter',
        )
        for selector in required:
            self.assertIn(selector, self.style_css, f'Missing CSS rule for {selector}')

    def test_no_hardcoded_hex_colors_outside_root(self):
        # Strip :root { ... } block(s) and comments before checking
        css = re.sub(r'/\*.*?\*/', '', self.style_css, flags=re.S)
        css_without_root = re.sub(r':root\s*\{[^}]*\}', '', css, flags=re.S)
        # Allow color tokens only inside :root (and optional [data-theme=...] blocks)
        css_without_themes = re.sub(r'\[data-theme=[^\]]+\]\s*\{[^}]*\}', '', css_without_root, flags=re.S)
        hexes = re.findall(r'#[0-9a-fA-F]{3,8}\b', css_without_themes)
        self.assertEqual(hexes, [], f'Found hardcoded hex colors outside :root: {hexes[:12]}')


if __name__ == '__main__':
    unittest.main()

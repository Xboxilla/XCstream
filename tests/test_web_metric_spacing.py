"""Web-only numeric spacing, including the actual live-update JavaScript."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xcstream.input_sources import has_lineup

ROOT = Path(__file__).resolve().parents[1]


class WebMetricSpacingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse((ROOT / 'xcstream_main.py').read_text())
        cls.functions = {n.name: n for n in cls.tree.body if isinstance(n, ast.FunctionDef)}
        cls.env = dict(CFG=SimpleNamespace(m3u_path='local.m3u', standard_m3u_enabled=True, hdhomerun_enabled=False, live_source='m3u'),
                       has_lineup=has_lineup,
                       HEALTH_LABEL_WIDTH=8, _format_recovery_summary=lambda *args: '0')
        for name in ('_render_web_status_line', '_web_status_script'):
            exec(compile(ast.Module(body=[cls.functions[name]], type_ignores=[]),
                         '<web spacing>', 'exec'), cls.env)
        node = next(n for n in cls.tree.body if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == '_WEB_CHROME_CSS' for t in n.targets))
        cls.css = eval(compile(ast.Expression(node.value), '<web CSS>', 'eval'), cls.env)

    def status(self, count=7, buffer=7):
        return dict(health='GREEN', lineup_count=count, buffer_mb=buffer,
                    disk_crit_mb=100000, disk_warn_mb=90000, active_tuners=2,
                    total_tuners=5, total_absorbed=3, total_recoveries=0,
                    recovery_time_seconds=0, sessions_total=9)

    def value(self, html, element):
        return re.search(r'id="' + element + r'"[^>]*>([^<]*)</span>', html).group(1)

    def test_initial_values_have_no_padding(self):
        for count in (7, 196, 153848):
            for buffer in (0, 7, 196, 153848, 1234.6):
                html = self.env['_render_web_status_line'](self.status(count, buffer))
                self.assertEqual(self.value(html, 'sb-lineup'), str(count))
                self.assertEqual(self.value(html, 'sb-buf'), f'{buffer:.0f} MB')
                self.assertEqual(html.count('class="compact-metric"'), 6)

    def test_starting_markup_has_same_groups(self):
        html = self.env['_render_web_status_line'](None)
        self.assertEqual(html.count('class="compact-metric"'), 6)
        self.assertEqual(self.value(html, 'sb-buf'), '0 MB')
        self.assertEqual(self.value(html, 'sb-lineup'), '0')
        for label in ('Active:', '◉ Absorbed:', '↻ Recovered:', 'Sessions:'):
            self.assertIn('<span class="compact-metric"><span class="dim">'+label+'</span> ', html)

    def test_local_css_only_controls_pair_spacing(self):
        self.assertIn('.sysbar .compact-metric{gap:1ch}', self.css)
        self.assertNotIn('#sb-lineup{', self.css)
        self.assertNotIn('#sb-buf{', self.css)
        self.assertIn('display:flex;gap:20px;flex-wrap:wrap;align-items:center', self.css)
        self.assertIn('.sysbar span{display:inline-flex;align-items:center;gap:6px}', self.css)

    def test_live_update_matches_initial_values(self):
        node = os.environ.get('NODE_BINARY') or shutil.which('node')
        self.assertTrue(node, 'Node.js required for JavaScript execution')
        cases = [self.status(c, b) | dict(version='0.9.11-beta', uptime='1m')
                 for c in (7, 196, 153848) for b in (0, 7, 196, 153848, 1234.6)]
        script = "const elements={};const document={getElementById:id=>elements[id]||(elements[id]={style:{}})};\n"
        script += self.env['_web_status_script']()
        script += '\nconst cases=' + json.dumps(cases) + ';console.log(JSON.stringify(cases.map(d=>{applyWebStatus(d,"");return [elements["sb-lineup"].textContent,elements["sb-buf"].textContent,elements["sb-active"].textContent,elements["sb-absorbed"].textContent,elements["sb-recoveries"].textContent,elements["sb-sessions"].textContent]})));'
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [[str(d['lineup_count']), f"{d['buffer_mb']:.0f} MB", '2/5', 3, '0', 9] for d in cases])

    def test_requested_metrics_grouped_without_changing_values_or_colors(self):
        html = self.env['_render_web_status_line'](self.status())
        for label in ('Active:', '◉ Absorbed:', '↻ Recovered:', 'Sessions:'):
            self.assertIn('<span class="compact-metric"><span class="dim">'+label+'</span> ', html)
        self.assertEqual(self.value(html, 'sb-active'), '2/5')
        self.assertEqual(self.value(html, 'sb-sessions'), '9')
        self.assertIn('<span style="gap:0"><span id="sb-absorbed" style="color:#c9d1d9">3</span></span>', html)
        self.assertIn('<span style="gap:0"><span id="sb-recoveries" style="color:#c9d1d9">0</span></span>', html)

    def test_health_keeps_fixed_width_and_is_not_compact(self):
        self.assertIn('#health-lbl{min-width:8ch;white-space:pre}', self.css)
        for health, label, color in (('GREEN','NOMINAL','#3fb950'),
                                     ('YELLOW','DEGRADED','#d29922'),
                                     ('RED','OUTAGE','#f85149')):
            html = self.env['_render_web_status_line'](self.status() | dict(health=health))
            self.assertIn(f'<span><span id="health-dot" style="color:{color}">●</span><span id="health-lbl" style="color:{color}">{label:<8}</span></span>', html)

    def test_an_empty_lineup_is_not_nominal(self):
        for health, has, shown in (('GREEN', True, 'NO CHANNELS'), ('RED', True, 'OUTAGE'), ('GREEN', False, 'NOMINAL')):
            with patch.object(self.env['CFG'], 'standard_m3u_enabled', has):
                html = self.env['_render_web_status_line'](self.status(0) | dict(health=health))
            self.assertEqual(self.value(html, 'health-lbl').strip(), shown)
        self.assertIn('color:#3fb950', html)
        node = os.environ.get('NODE_BINARY') or shutil.which('node')
        self.assertTrue(node, 'Node.js required for JavaScript execution')
        script = ("const elements={};const document={getElementById:id=>elements[id]||(elements[id]={style:{}})};\n" + self.env['_web_status_script']()
                  + ';applyWebStatus(' + json.dumps(self.status(0) | dict(version='1', uptime='')) + ');const l=elements["health-lbl"];console.log(l.textContent+l.style.color)')
        self.assertEqual(subprocess.check_output([node, '-e', script], text=True, timeout=10).strip(), 'NO CHANNELS#d29922')

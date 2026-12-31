"""Execute real dashboard polling, not only source-string expectations."""
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

class ServicePollingTests(unittest.TestCase):
    def test_dashboard_allows_only_one_outstanding_poll_and_recover_from_error(self):
        module = runpy.run_path(str(ROOT/'xcstream_main.py'), run_name='polling_service_test')
        g = module['_render_dashboard'].__globals__
        node = os.environ.get('NODE_BINARY') or shutil.which('node')
        self.assertTrue(node, 'Node.js required for live refresh execution test')
        with tempfile.TemporaryDirectory() as directory:
            cfg = module['Config'](direct_enabled=True)
            with patch.dict(g, CFG=cfg, _state=module['EmulatorState'](Path(directory), 5), BUFFER_DIR=Path(directory)):
                html = module['_render_dashboard']()
                script = re.search(r'<script>(.*?)</script>', html, re.S).group(1)
                harness = '''
const elements={}; const document={title:'',getElementById:id=>{
 return elements[id]||(elements[id]={style:{},hidden:true,textContent:'',innerHTML:''});
}};
const setTimeout=()=>0,clearTimeout=()=>{},setInterval=()=>{};
let calls=0,release;
const fetch=()=>{calls++;return new Promise(resolve=>{release=resolve;});};
''' + script + '''
(async()=>{
 const first=poll(); await poll(); if(calls!==1)throw Error('overlapping fetch');
 release({ok:false}); await first;
 if(elements['fetch-state'].hidden)throw Error('missing stale notice');
 const second=poll(); if(calls!==2)throw Error('retry failed');
 release({ok:true,json:async()=>_boot});await second;
 if(!elements['fetch-state'].hidden)throw Error('stale notice not cleared');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exit(1);});
'''
                result = subprocess.run([node, '-e', harness], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), 'PASS')

if __name__ == '__main__': unittest.main()

"""OWNER-RUN OFFLINE release signing. Never run against production private keys in CI.

The owner supplies six previously qualified ZIPs on offline storage. Only
public signed metadata is returned. Root keys are not used for release signing.
"""
import argparse
from datetime import datetime,timedelta,timezone
import getpass
import hashlib
import json
from pathlib import Path
import sys
import unicodedata
import zipfile

from cryptography.hazmat.primitives import serialization
from securesystemslib.signer import CryptoSigner
from tuf.api.metadata import Metadata,Targets,TargetFile,Snapshot,Timestamp,MetaFile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from xcstream.update_catalog import Version,TARGETS


def sign_release(root_bytes, signers, archives, tag, highlights, output, *, metadata_version, previous=None, now=None):
    root=Metadata.from_bytes(root_bytes)
    root.signed.verify_delegate('root',root.signed_bytes,root.signatures)
    now=now or datetime.now(timezone.utc)
    if root.signed.expires<=now:raise ValueError('Root metadata has expired')
    Version.parse(tag)
    if not tag.startswith('v') or type(metadata_version) is not int or metadata_version<1:
        raise ValueError('Invalid release or metadata version')
    if len(highlights)>5 or any(not isinstance(h,str) or not h.strip() or len(h)>160
            or any(unicodedata.category(c).startswith('C') for c in h) for h in highlights):
        raise ValueError('Provide at most five concise plain-text highlights')
    if previous is not None:
        for role in ('targets','snapshot','timestamp'):
            old=Metadata.from_file(str(Path(previous)/(role+'.json')))
            root.signed.verify_delegate(role,old.signed_bytes,old.signatures)
            if metadata_version<=old.signed.version:raise ValueError('Metadata version must increase')
    elif metadata_version!=1:
        raise ValueError('Previous signed metadata is required for subsequent versions')
    if set(signers)!={'targets','snapshot','timestamp'}:raise ValueError('Three release roles required')
    for role,signer in signers.items():
        if signer.public_key.keyid not in root.signed.roles[role].keyids:
            raise ValueError('Signing key does not match the public root')
    targets={}
    for target in sorted(TARGETS):
        name=f'XCstream-{tag[1:]}-{target}.zip';path=Path(archives)/name
        # Signing does not replace native qualification; require clean build
        # identity and the exact platform/version before authenticating hashes.
        with zipfile.ZipFile(path) as archive:
            info=archive.getinfo(name[:-4]+'/BUILD.json')
            if info.file_size>2*1024**2:raise ValueError('Build manifest exceeds bound')
            build=json.loads(archive.read(info))
        if (build.get('version')!=tag[1:] or build.get('target')!=target
                or build.get('tracked_tree_dirty') is not False):
            raise ValueError('Release package build identity mismatch')
        entry=TargetFile.from_file(name,str(path))
        entry.unrecognized_fields['custom']=dict(version=tag,target=target,highlights=list(highlights))
        targets[name]=entry
    def signed(value,role):
        metadata=Metadata(value);metadata.sign(signers[role])
        root.signed.verify_delegate(role,metadata.signed_bytes,metadata.signatures)
        return metadata.to_bytes()
    def ref(data):return MetaFile(metadata_version,len(data),{'sha256':hashlib.sha256(data).hexdigest()})
    target_bytes=signed(Targets(version=metadata_version,expires=min(root.signed.expires,now+timedelta(days=90)),
                               targets=targets),'targets')
    snapshot=signed(Snapshot(version=metadata_version,expires=min(root.signed.expires,now+timedelta(days=30)),
                            meta={'targets.json':ref(target_bytes)}),'snapshot')
    timestamp=signed(Timestamp(version=metadata_version,expires=min(root.signed.expires,now+timedelta(days=7)),
                              snapshot_meta=ref(snapshot)),'timestamp')
    output=Path(output);output.mkdir(mode=0o700,parents=False,exist_ok=False)
    files={'root.json':root_bytes,f'{root.signed.version}.root.json':root_bytes,
           'targets.json':target_bytes,f'{metadata_version}.targets.json':target_bytes,
           'snapshot.json':snapshot,f'{metadata_version}.snapshot.json':snapshot,'timestamp.json':timestamp}
    for name,data in files.items():
        with (output/name).open('xb') as stream:stream.write(data)
    return {name:hashlib.sha256(data).hexdigest() for name,data in files.items()}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offline-confirmed',action='store_true',required=True)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--root-sha256',required=True)
    parser.add_argument('--private-directory',type=Path,required=True)
    parser.add_argument('--archives',type=Path,required=True)
    parser.add_argument('--version',required=True)
    parser.add_argument('--metadata-version',type=int,required=True)
    parser.add_argument('--previous-metadata',type=Path)
    parser.add_argument('--highlight',action='append',default=[])
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    if not sys.stdin.isatty():parser.error('Use an interactive offline terminal')
    def offline(event,_):
        if event.startswith('socket.'):raise RuntimeError('Offline signing prohibits network access')
    sys.addaudithook(offline)
    try:
        root=args.root.read_bytes()
        if hashlib.sha256(root).hexdigest()!=args.root_sha256:raise ValueError('Root fingerprint mismatch')
        signers={}
        for role in ('targets','snapshot','timestamp'):
            password=getpass.getpass(f'{role} passphrase: ').encode()
            key=serialization.load_pem_private_key((args.private_directory/(role+'.pem')).read_bytes(),password)
            signers[role]=CryptoSigner(key)
        hashes=sign_release(root,signers,args.archives,args.version,args.highlight,args.output,
                            metadata_version=args.metadata_version,previous=args.previous_metadata)
    except Exception as error:
        print(f'Release signing failed ({type(error).__name__}); do not publish partial output.',file=sys.stderr)
        return 1
    for name,digest in hashes.items():print(f'{digest}  {name}')
    print('Return only these public metadata files. Retain all private keys offline.')
    print('Timestamp metadata expires after seven days. Renew with a higher version before expiration.')
    return 0


if __name__=='__main__':raise SystemExit(main())

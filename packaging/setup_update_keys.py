"""Owner-run OFFLINE bootstrap of XCstream's TUF trust root.

Never run this for production keys on a connected development/CI machine.
Private keys are encrypted PKCS8; only public/root.json may enter the project.
Use --help for the offline procedure. No production updater consumes this
output until the owner returns and approves its public fingerprint.
"""
import argparse
from datetime import datetime, timedelta, timezone
import getpass
import hashlib
import os
from pathlib import Path
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from securesystemslib.signer import CryptoSigner
from tuf.api.metadata import Metadata, Root

NAMES = ('root-1', 'root-2', 'root-3', 'targets', 'snapshot', 'timestamp')


def create_keys(destination, passwords):
    """Exclusive destination; no overwrites; caller supplies hidden passwords."""
    if set(passwords) != set(NAMES) or any(len(p) < 20 for p in passwords.values()):
        raise ValueError('Each key needs a passphrase of at least 20 characters.')
    destination = Path(destination)
    # Never replace a pre-existing directory (even empty), file or symlink.
    destination.mkdir(mode=0o700)
    private = destination / 'private'
    private.mkdir(mode=0o700)
    public = destination / 'public'
    public.mkdir(mode=0o700)
    signers = {}
    for name in NAMES:
        key = Ed25519PrivateKey.generate()
        password = passwords[name].encode('utf-8')
        encrypted = key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(password))
        path = private / (name + '.pem')
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(encrypted); stream.flush(); os.fsync(stream.fileno())
        # Verify the on-disk encrypted key can be recovered before publishing root.
        restored = serialization.load_pem_private_key(path.read_bytes(), password)
        signers[name] = CryptoSigner(restored)
    root = Root(version=1, expires=datetime.now(timezone.utc)+timedelta(days=365),
                consistent_snapshot=True)
    root.roles['root'].threshold = 2
    for name, signer in signers.items():
        root.add_key(signer.public_key, 'root' if name.startswith('root-') else name)
    metadata = Metadata(root)
    for name in NAMES[:3]: metadata.sign(signers[name], append=True)
    root.verify_delegate('root', metadata.signed_bytes, metadata.signatures)
    data = metadata.to_bytes()
    with (public/'root.json').open('xb') as stream:
        stream.write(data); stream.flush(); os.fsync(stream.fileno())
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Prepare the pinned dependencies while online, then disconnect networking. '
        'Run on a trusted offline computer with an encrypted removable destination '
        'outside the repository. Retain private keys offline, separate the three '
        'root keys across independent backups, and store passphrases separately. '
        'Return only public/root.json and its printed SHA256. Renew root metadata '
        'before its one-year expiration using at least two root keys.'))
    parser.add_argument('--destination', required=True, type=Path)
    parser.add_argument('--offline-confirmed', action='store_true', required=True)
    args = parser.parse_args()
    if not sys.stdin.isatty(): parser.error('Use an interactive offline terminal.')
    if os.name != 'posix': parser.error('Run key setup on macOS or Linux; Windows ACL setup is not qualified.')
    destination = args.destination.expanduser().absolute()
    script = Path(__file__).resolve()
    repository = next((p for p in script.parents if (p/'.git').exists()), script.parent)
    if destination.resolve().is_relative_to(repository):
        parser.error('Private keys must be stored outside the repository.')
    if destination.exists() or destination.is_symlink(): parser.error('Destination must not already exist.')
    # This does not prove the computer is air-gapped; it prevents accidental
    # network calls by this process. The owner confirms physical isolation.
    def no_network(event, _args):
        if event.startswith('socket.'): raise RuntimeError('Offline key setup prohibits network access.')
    sys.addaudithook(no_network)
    passwords = {}
    for name in NAMES:
        while True:
            value = getpass.getpass(f'{name} passphrase (20+ characters): ')
            confirm = getpass.getpass('Confirm passphrase: ')
            if len(value) >= 20 and value == confirm:
                passwords[name] = value; break
            print('Passphrases must match and contain at least 20 characters.')
    try:
        fingerprint = create_keys(destination, passwords)
    except Exception as error:
        # Do not print exception messages that might contain sensitive input.
        print(f'Key setup failed ({type(error).__name__}). Preserve any partial encrypted directory; '
              'do not use it as a trust root.', file=sys.stderr)
        return 1
    print('Public root SHA256: ' + fingerprint)
    print('Return only public/root.json and this fingerprint. Keep private/ and passphrases offline.')
    return 0


if __name__ == '__main__': raise SystemExit(main())

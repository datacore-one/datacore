"""Functional token authorization at the execution boundary, including restart.

The live caller contract is undefined. Component cases do not green the promise.
Synthetic fixture keys only; no cryptographic search.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install


@pytest.mark.parametrize("algorithm", ["hmac", "ed25519"])
@pytest.mark.parametrize("change", ["action", "scope", "expiry", "signature", "actor"])
def test_signed_envelope_rejects_mismatched_execution_claims(
    tmp_path, algorithm, change
):
    i = Install(tmp_path)
    p = i.py(
        """import sys,json,base64
from algos import capability as C
algorithm,change=sys.argv[1:]
if algorithm=='hmac':
    key=b'public-promise-test-fixture-key'
    sign=lambda **kw:C.sign_hmac(key,**kw)
    verify=lambda token,**kw:C.verify_hmac(key,token,**kw)
else:
    private,key=C.generate_ed25519_keypair()
    sign=lambda **kw:C.sign_ed25519(private,**kw)
    verify=lambda token,**kw:C.verify_ed25519(key,token,**kw)
token=sign(actor='owner',action='write approved report',scope='1-team',expires_at=100,nonce='fixture')
claims=verify(token,expected_action='write approved report',expected_scope='1-team',now=10)
assert claims.actor=='owner'
if change=='signature':
    parts=token.split('.'); parts[2]=('A' if parts[2][0]!='A' else 'B')+parts[2][1:]; token='.'.join(parts)
if change=='actor':
    parts=token.split('.'); payload=json.loads(base64.urlsafe_b64decode(parts[1])); payload['actor']='other'
    parts[1]=base64.urlsafe_b64encode(json.dumps(payload).encode()).decode(); token='.'.join(parts)
try:
    verify(token,expected_action='write different report' if change=='action' else 'write approved report',
           expected_scope='2-other' if change=='scope' else '1-team',now=101 if change=='expiry' else 10)
except C.CapabilityError:
    print('refused')
else:
    raise AssertionError('changed execution claim accepted')
""",
        algorithm,
        change,
    )
    assert p.stdout.strip() == "refused"


@pytest.mark.parametrize("algorithm", ["hmac", "ed25519"])
@pytest.mark.parametrize("expiry", [float("inf"), float("-inf"), float("nan"), True, False, None, '100', [], {}])
def test_nonfinite_or_nonnumeric_expiry_never_authorizes(tmp_path, algorithm, expiry):
    import json

    i = Install(tmp_path)
    result = i.py("""import json,sys
from algos import capability as C
algorithm,expiry=sys.argv[1],json.loads(sys.argv[2])
if algorithm=='hmac':
    key=b'public-fixture-key'; sign=C.sign_hmac; verify=C.verify_hmac; private=key
else:
    private,key=C.generate_ed25519_keypair(); sign=C.sign_ed25519; verify=C.verify_ed25519
try:
    token=sign(private,actor='owner',action='write exact report',scope='1-team',expires_at=expiry,nonce='fixture')
    verify(key,token,expected_action='write exact report',expected_scope='1-team',now=-10,nonces=C.NonceRegistry())
except C.CapabilityError:
    print('refused')
else:
    raise AssertionError('invalid expiry authorized')
""", algorithm, json.dumps(expiry))
    assert result.stdout.strip() == "refused"


@pytest.mark.parametrize('algorithm', ['hmac','ed25519'])
def test_single_registry_consumes_once_allows_new_token_and_refuses_after_expiry(tmp_path,algorithm):
    i=Install(tmp_path)
    result=i.py("""import sys
from algos import capability as C
algorithm=sys.argv[1]
if algorithm=='hmac':
    private=key=b'public-promise-test-key'; sign=C.sign_hmac; verify=C.verify_hmac
else:
    private,key=C.generate_ed25519_keypair(); sign=C.sign_ed25519; verify=C.verify_ed25519
registry=C.NonceRegistry()
def token(nonce): return sign(private,actor='owner',action='exact action',scope='1-team',expires_at=100,nonce=nonce)
def use(value,now=10): return verify(key,value,expected_action='exact action',expected_scope='1-team',now=now,nonces=registry)
one=token('one'); assert use(one).actor=='owner'
try: use(one)
except C.CapabilityError: pass
else: raise AssertionError('single registry accepted token twice')
assert use(token('two')).actor=='owner'
assert use(token('before-expiry'),now=99.999).actor=='owner'
try: use(token('after-expiry'),now=100.001)
except C.CapabilityError: pass
else: raise AssertionError('expired approval still authorizes')
print('single-use and boundary checked')
""",algorithm)
    assert result.stdout.strip()=='single-use and boundary checked'


@pytest.mark.parametrize("algorithm", ["hmac", "ed25519"])
def test_single_use_survives_verifier_process_restart(tmp_path, algorithm):
    i = Install(tmp_path)
    # Synthetic key material stays in this temporary caller installation.
    i.py("""import sys
from pathlib import Path
from algos import capability as C
from cryptography.hazmat.primitives import serialization as S
folder=Path(sys.argv[1]); algorithm=sys.argv[2]
if algorithm=='hmac':
    private=b'public-promise-test-key'; key=private; sign=C.sign_hmac
else:
    private,key=C.generate_ed25519_keypair(); sign=C.sign_ed25519
    key=key.public_bytes(S.Encoding.Raw,S.PublicFormat.Raw)
(folder/'key').write_bytes(key)
(folder/'token').write_text(sign(private,actor='owner',action='write exact report',scope='1-team',expires_at=100,nonce='single-use'))
""", i.home, algorithm)
    consume = """import sys
from pathlib import Path
from algos import capability as C
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
folder=Path(sys.argv[1]); algorithm=sys.argv[2]; key=(folder/'key').read_bytes()
verify=C.verify_hmac if algorithm=='hmac' else C.verify_ed25519
if algorithm=='ed25519': key=Ed25519PublicKey.from_public_bytes(key)
try:
    claim=verify(key,(folder/'token').read_text(),expected_action='write exact report',expected_scope='1-team',now=10,nonces=C.NonceRegistry())
except C.CapabilityError:
    print('refused')
else:
    print('authorized:'+claim.actor)
"""
    first = i.py(consume, i.home, algorithm)
    assert first.stdout.strip() == "authorized:owner", "valid approval was not usable"
    second = i.py(consume, i.home, algorithm)
    assert second.stdout.strip() == "refused", (
        "expected-red: public nonce registry permits replay after verifier restart; durable consumption is not implemented"
    )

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
@pytest.mark.parametrize("change", ["action", "scope", "expiry", "signature"])
def test_signed_envelope_rejects_mismatched_execution_claims(
    tmp_path, algorithm, change
):
    i = Install(tmp_path)
    p = i.py(
        """import sys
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


def test_live_approval_binding_is_not_verified_without_a_caller_contract():
    # This is an explicit incomplete-coverage failure, not a product regression.
    # Do not replace it with an invented environment variable or an xfail/skip.
    pytest.fail(
        "not verified: approval caller has no defined trusted-key, actor/action binding or durable nonce interface; cross-process execution eval is pending design"
    )

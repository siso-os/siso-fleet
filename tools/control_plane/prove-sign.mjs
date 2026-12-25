// Teeth siso.proof/3. Authenticate the witness only. Run Teeth separately for live proof checks.
import { createHash, createPrivateKey, createPublicKey, sign, verify } from 'node:crypto';
import { readFileSync } from 'node:fs';
function canonical(v) {
  if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']';
  if (v && typeof v === 'object')
    return (
      '{' +
      Object.keys(v)
        .sort()
        .map((k) => JSON.stringify(k) + ':' + canonical(v[k]))
        .join(',') +
      '}'
    );
  return JSON.stringify(v);
}
export function witnessOf({ schema, feature, verifier, tree, runs, planted, node }) {
  if (
    schema !== 'siso.proof/3' ||
    typeof feature !== 'string' ||
    typeof node !== 'string' ||
    !tree ||
    typeof tree.sha256 !== 'string' ||
    ![verifier, runs, planted].every(Array.isArray)
  )
    throw Error('invalid receipt');
  return createHash('sha256')
    .update(canonical({ schema, feature, verifier, tree, runs, planted, node }))
    .digest('hex');
}
export function signReceipt(r, key) {
  const witness = witnessOf(r);
  if (key.asymmetricKeyType !== 'ed25519' || (r.witness !== undefined && r.witness !== witness))
    throw Error('invalid key or stale witness');
  return { ...r, witness, ed25519: sign(null, Buffer.from(witness), key).toString('base64') };
}
export function verifyReceipt(r, key) {
  try {
    const bytes = Buffer.from(r.ed25519, 'base64');
    return (
      key.asymmetricKeyType === 'ed25519' &&
      bytes.toString('base64') === r.ed25519 &&
      r.witness === witnessOf(r) &&
      verify(null, Buffer.from(r.witness), key, bytes)
    );
  } catch {
    return false;
  }
}
if (import.meta.main) {
  try {
    const [mode, file, pem] = process.argv.slice(2);
    const receipt = JSON.parse(readFileSync(file, 'utf8'));
    const key = readFileSync(pem);
    if (mode === 'sign') console.log(JSON.stringify(signReceipt(receipt, createPrivateKey(key))));
    else if (mode === 'verify' && verifyReceipt(receipt, createPublicKey(key))) console.log('verified');
    else throw Error();
  } catch {
    console.error('Receipt operation failed. Usage: sign|verify receipt.json key.pem');
    process.exitCode = 1;
  }
}

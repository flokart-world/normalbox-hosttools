// Returns the Authorization header of the upstream of the request.
//
// The request must have the variables normalbox_upstream, the name of the
// upstream, and normalbox_secret_file, the file that holds its secret. The
// file is read for each request, and a newline at its end is not part of the
// secret. Throws when the file cannot be read or does not hold a Bearer
// credential.
import fs from 'fs';

// b64token of RFC 6750.
const BEARER_SECRET = /^[A-Za-z0-9._~+\/-]+=*$/;

function authorization(request) {
    const secret = fs
        .readFileSync(request.variables.normalbox_secret_file, 'utf8')
        .replace(/\n$/, '');
    if (!BEARER_SECRET.test(secret)) {
        throw new Error(`the secret of upstream ${request.variables.normalbox_upstream} is not a Bearer credential`);
    }
    return `Bearer ${secret}`;
}

export default { authorization };

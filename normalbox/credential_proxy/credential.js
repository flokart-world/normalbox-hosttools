// Returns the value of the header that carries the secret of the upstream of
// the request.
//
// The request must have the following variables:
//
//   normalbox_upstream        The name of the upstream.
//   normalbox_upstream_type   The type of the upstream, bearer or custom.
//   normalbox_secret_file     The file that holds the secret.
//
// The file is read for each request, and a newline at its end is not part of
// the secret. Throws when the file cannot be read or does not hold a secret
// of the form that the type requires.
import fs from 'fs';

// njs 1.0.2 matches `$` also before a newline at the end of a text, so a
// pattern that must match the whole text ends with (?![\s\S]).
//
// b64token of RFC 6750.
const BEARER_SECRET = /^[A-Za-z0-9._~+\/-]+=*(?![\s\S])/;
// The visible characters of ASCII, without the space.
const CUSTOM_SECRET = /^[\x21-\x7e]+(?![\s\S])/;

function header_value(request) {
    const variables = request.variables;
    const upstream = variables.normalbox_upstream;
    const secret = fs
        .readFileSync(variables.normalbox_secret_file, 'utf8')
        .replace(/\n(?![\s\S])/, '');
    switch (variables.normalbox_upstream_type) {
    case 'bearer':
        if (!BEARER_SECRET.test(secret)) {
            throw new Error(`the secret of upstream ${upstream} is not a Bearer credential`);
        }
        return `Bearer ${secret}`;
    case 'custom':
        if (!CUSTOM_SECRET.test(secret)) {
            throw new Error(`the secret of upstream ${upstream} has a character that is not a visible character of ASCII`);
        }
        return secret;
    default:
        throw new Error(`upstream ${upstream} has an unknown type`);
    }
}

export default { header_value };

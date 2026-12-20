// Gives the credentials that the proxy adds to a request for an upstream.
// The handlers read the upstream from the variables normalbox_* of the
// request.
//
// The file of the secret is read for each use, and a newline at its end is
// not part of the secret.
import fs from 'fs';
import cncf_distribution from 'cncf_distribution.js';

// XXX: The njs engine of njs 1.0.2 matches `$` also before a newline at the
// end of a text, but ECMAScript 5.1, which the engine follows, matches it
// only at the end. njs_regex_compile() of external/njs_regex.c compiles a
// pattern without PCRE2_DOLLAR_ENDONLY. So a pattern that must match the
// whole text ends with (?![\s\S]).
//
// b64token of RFC 6750.
const BEARER_SECRET = /^[A-Za-z0-9._~+\/-]+=*(?![\s\S])/;
// The visible characters of ASCII, without the space.
const CUSTOM_SECRET = /^[\x21-\x7e]+(?![\s\S])/;
// The proxy sends the token of the realm as `Authorization: Bearer <token>`,
// which takes a b64token of RFC 6750. A token with another character, such as
// a newline, could break the header.
const REALM_TOKEN = BEARER_SECRET;
// The lifetime of a token without expires_in (Token Authentication
// Specification of CNCF Distribution).
const DEFAULT_REALM_TOKEN_LIFETIME_IN_SECONDS = 60;
// A token is used until this time before it expires, so that it does not
// expire while the registry checks it.
const REALM_TOKEN_LIFETIME_MARGIN_IN_SECONDS = 30;
const MILLISECONDS_PER_SECOND = 1000;

// Returns the secret of the upstream of `request`. Throws when the file
// cannot be read, or when `is_valid` rejects the secret. The message of the
// error then ends with `rejection`, which states what is wrong with the
// secret.
function read_secret(request, is_valid, rejection) {
    const variables = request.variables;
    const secret = fs
        .readFileSync(variables.normalbox_secret_file, 'utf8')
        .replace(/\n(?![\s\S])/, '');
    if (!is_valid(secret)) {
        throw new Error(`the secret of upstream ${variables.normalbox_upstream} ${rejection}`);
    }
    return secret;
}

// The handler of js_set for the types bearer and custom. Returns the value of
// the header that carries the secret. Throws when the file cannot be read or
// does not hold a secret of the form that the type requires.
function header_value(request) {
    const variables = request.variables;
    switch (variables.normalbox_upstream_type) {
    case 'bearer':
        return `Bearer ${read_secret(
            request, (secret) => BEARER_SECRET.test(secret), 'is not a Bearer credential')}`;
    case 'custom':
        return read_secret(
            request,
            (secret) => CUSTOM_SECRET.test(secret),
            'has a character that is not a visible character of ASCII');
    default:
        throw new Error(`upstream ${variables.normalbox_upstream} has an unknown type`);
    }
}

function build_challenge_cache_key(request) {
    return `${request.variables.normalbox_upstream} challenge`;
}

// Returns the challenge of the registry, and null for a registry that needs
// no token.
async function fetch_challenge(request) {
    const reply = await ngx.fetch(`${request.variables.normalbox_url}/v2/`);
    switch (reply.status) {
    case 200:
        return null;
    case 401: {
        const challenge = cncf_distribution.parse_challenge(reply.headers.get('WWW-Authenticate'));
        if (challenge === null) {
            throw new Error('the registry asks for credentials without a challenge of Bearer');
        }
        return challenge;
    }
    default:
        throw new Error(`the registry answers ${reply.status} to /v2/`);
    }
}

async function fetch_challenge_with_cache(request, cache) {
    const key = build_challenge_cache_key(request);
    const cached_challenge_json = cache.get(key);
    if (cached_challenge_json === undefined) {
        const challenge = await fetch_challenge(request);
        cache.set(key, JSON.stringify(challenge));
        return challenge;
    } else {
        return JSON.parse(cached_challenge_json);
    }
}

// Returns the credentials of Basic that the upstream of the type
// cncf-distribution sends to the realm. Throws when the file cannot be read
// or does not hold credentials of Basic.
function read_cncf_distribution_secret(request) {
    return read_secret(
        request,
        cncf_distribution.is_basic_credentials,
        'is not of the form <user>:<password> of visible characters of ASCII');
}

async function fetch_realm_token(request, challenge, scopes) {
    const secret = read_cncf_distribution_secret(request);
    const parameters = [];
    if (challenge.service) {
        parameters.push(`service=${encodeURIComponent(challenge.service)}`);
    }
    scopes.forEach((scope) => parameters.push(`scope=${encodeURIComponent(scope)}`));
    const separator = challenge.realm.includes('?') ? '&' : '?';
    const reply = await ngx.fetch(`${challenge.realm}${separator}${parameters.join('&')}`, {
        headers: {Authorization: `Basic ${Buffer.from(secret).toString('base64')}`},
    });
    if (reply.status !== 200) {
        throw new Error(`the realm ${challenge.realm} answers ${reply.status}`);
    }
    const body = await reply.json();
    const token = body.token || body.access_token;
    if (typeof token !== 'string') {
        throw new Error(`the realm ${challenge.realm} gives no token`);
    }
    if (!REALM_TOKEN.test(token)) {
        throw new Error(
            `the realm ${challenge.realm} gives a token that is not a b64token of RFC 6750`);
    }
    const lifetime_in_seconds = typeof body.expires_in === 'number'
        ? body.expires_in
        : DEFAULT_REALM_TOKEN_LIFETIME_IN_SECONDS;
    return {token, lifetime_in_seconds};
}

// Returns a token of the realm for the main request of `request`. Keeps the
// token in `cache` until the margin before it expires.
async function fetch_realm_token_with_cache(request, cache, challenge) {
    const variables = request.variables;
    // $request_uri is the URI of the original request. XXX: The
    // documentation does not state what $request_method gives in a
    // subrequest. ngx_http_variable_request_method() of
    // src/http/ngx_http_variables.c of nginx 1.31.11 gives the method of the
    // main request (r->main->method_name).
    const scopes = cncf_distribution.select_scopes({
        method: variables.request_method,
        request_uri: variables.request_uri,
    });
    const key = `${variables.normalbox_upstream} token ${scopes.join(' ')}`;
    const cached_realm_token = cache.get(key);
    if (cached_realm_token === undefined) {
        const fetched = await fetch_realm_token(request, challenge, scopes);
        const cache_lifetime_in_seconds =
            fetched.lifetime_in_seconds - REALM_TOKEN_LIFETIME_MARGIN_IN_SECONDS;
        if (cache_lifetime_in_seconds > 0) {
            cache.set(key, fetched.token, cache_lifetime_in_seconds * MILLISECONDS_PER_SECOND);
        }
        return fetched.token;
    } else {
        return cached_realm_token;
    }
}

// The handler of js_content for the subrequest of auth_request of the type
// cncf-distribution. Answers 204 with the value of Authorization for the main
// request. Answers 401 to a request without a proxy token that the upstream
// accepts, and 502 when the proxy cannot get a token.
async function authorize_cncf_distribution_request(request) {
    const variables = request.variables;
    const proxy_tokens = variables.normalbox_proxy_tokens.split(' ');
    if (!cncf_distribution.accepts_proxy_token(request.headersIn.Authorization, proxy_tokens)) {
        request.return(401);
        return;
    }
    // Requests that miss the cache at the same time each read the challenge
    // and each get a token from the realm, and the last value stays in the
    // cache. The duplicates cost only extra requests to the registry and the
    // realm, so the requests do not wait for each other.
    const cache = ngx.shared[variables.normalbox_cache_zone];
    try {
        const challenge = await fetch_challenge_with_cache(request, cache);
        // A registry that needs no token gets no Authorization.
        request.headersOut[variables.normalbox_authorization_header] = challenge === null
            ? ''
            : `Bearer ${await fetch_realm_token_with_cache(request, cache, challenge)}`;
        request.return(204);
    } catch (error) {
        request.error(`upstream ${variables.normalbox_upstream}: ${error.message}`);
        // The registry or its realm can change, so the next request reads
        // the challenge again.
        cache.delete(build_challenge_cache_key(request));
        request.return(502);
    }
}

export default {
    header_value,
    authorize_cncf_distribution_request,
};

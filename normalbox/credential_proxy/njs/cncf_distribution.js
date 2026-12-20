// Reads the parts of the protocol of CNCF Distribution that the proxy needs:
// the credentials of the box, the scopes of a request and the challenge of a
// registry. The module has no state and calls no API of nginx.

// XXX: The njs engine of njs 1.0.2 matches `$` also before a newline at the
// end of a text, but ECMAScript 5.1, which the engine follows, matches it
// only at the end. njs_regex_compile() of external/njs_regex.c compiles a
// pattern without PCRE2_DOLLAR_ENDONLY. So a pattern that must match the
// whole text ends with (?![\s\S]).
const END = '(?![\\s\\S])';

// `<user>:<password>` of the visible characters of ASCII. The user cannot
// have `:`, because the first `:` ends the user (RFC 7617, section 2).
const CNCF_DISTRIBUTION_SECRET = /^[\x21-\x39\x3b-\x7e]+:[\x21-\x7e]+(?![\s\S])/;

// The name of a repository in the specification of the distribution of OCI.
const NAME_COMPONENT = '[a-z0-9]+(?:(?:\\.|_|__|-+)[a-z0-9]+)*';
const REPOSITORY_NAME = `${NAME_COMPONENT}(?:/${NAME_COMPONENT})*`;
const REPOSITORY_PATH = new RegExp(`^/v2/(${REPOSITORY_NAME})/(?:blobs|manifests|tags|referrers)/`);
const REPOSITORY = new RegExp(`^${REPOSITORY_NAME}${END}`);
// The name of a scheme is case-insensitive (RFC 9110, section 11.1).
const BASIC_CREDENTIALS = /^Basic ([A-Za-z0-9+\/]+=*)(?![\s\S])/i;
// The parameters of a challenge (RFC 9110, section 11.2), whose values are
// quoted-strings.
const QUOTED_STRING = '"((?:[^"\\\\]|\\\\.)*)"';
const CHALLENGE = new RegExp(`^Bearer (?:[A-Za-z]+=${QUOTED_STRING}(?:, ?|${END}))+${END}`, 'i');
const CHALLENGE_PARAMETER = `([A-Za-z]+)=${QUOTED_STRING}`;
const QUOTED_PAIR = /\\(.)/g;
// The realm gets the secret, so it must use TLS.
const HTTPS_PREFIX = 'https://';

// Returns whether `secret` has the form `<user>:<password>` of the
// credentials of Basic.
function is_basic_credentials(secret) {
    return CNCF_DISTRIBUTION_SECRET.test(secret);
}

// Returns the password of the credentials of `Basic` in `authorization`, and
// null when `authorization` has no such credentials.
function read_basic_password(authorization) {
    const match = typeof authorization === 'string'
        ? BASIC_CREDENTIALS.exec(authorization)
        : null;
    if (match === null) {
        return null;
    } else {
        const credentials = Buffer.from(match[1], 'base64').toString();
        const separator = credentials.indexOf(':');
        return separator < 0 ? null : credentials.slice(separator + 1);
    }
}

// Returns whether `authorization` has credentials of `Basic` with any user
// and with a password in `proxy_tokens`.
function accepts_proxy_token(authorization, proxy_tokens) {
    const password = read_basic_password(authorization);
    return password !== null && proxy_tokens.includes(password);
}

const MOUNT_SOURCE_PREFIX = 'from=';

// Returns the text that a component of a URI encodes, and null for a
// malformed component.
function decode_component(component) {
    try {
        return decodeURIComponent(component);
    } catch (error) {
        return null;
    }
}

// Returns the actions of the scope of a repository for a request with
// `method`.
function select_actions(method) {
    switch (method) {
    case 'GET':
    case 'HEAD':
        return 'pull';
    case 'DELETE':
        return 'delete';
    default:
        return 'pull,push';
    }
}

// Returns the scopes of the token for a request for a repository.
// `repository_request` has `repository`, `method` and `query`. The njs
// engine supports no destructuring of a parameter, as its compatibility
// page states.
function select_repository_scopes(repository_request) {
    const query = repository_request.query;
    const actions = select_actions(repository_request.method);
    const scopes = [`repository:${repository_request.repository}:${actions}`];
    // A mount of a blob (`?mount=<digest>&from=<name>`) reads the blob from
    // the repository `<name>`.
    // The compatibility page of njs lists no for...of in the statements of
    // the njs engine.
    query.split('&')
        .filter((parameter) => parameter.startsWith(MOUNT_SOURCE_PREFIX))
        .map((parameter) => decode_component(parameter.slice(MOUNT_SOURCE_PREFIX.length)))
        .filter((source) => source !== null && REPOSITORY.test(source))
        .forEach((source) => scopes.push(`repository:${source}:pull`));
    return scopes;
}

// Returns the scopes of the token for a request of the API of the registry.
// `api_request` has `method` and `request_uri`.
function select_scopes(api_request) {
    const method = api_request.method;
    const request_uri = api_request.request_uri;
    const query_start = request_uri.indexOf('?');
    const path = query_start < 0 ? request_uri : request_uri.slice(0, query_start);
    const query = query_start < 0 ? '' : request_uri.slice(query_start + 1);
    const match = REPOSITORY_PATH.exec(path);
    // A path that names no repository, such as /v2/, needs no scope of a
    // repository.
    return match
        ? select_repository_scopes({repository: match[1], method, query})
        : [];
}

// Returns the realm and the service of a challenge of `Bearer`, and null for
// another challenge. Throws when the realm does not use TLS.
function parse_challenge(header) {
    const parameters = {};
    if (typeof header === 'string' && CHALLENGE.test(header)) {
        const pattern = new RegExp(CHALLENGE_PARAMETER, 'g');
        let match;
        while ((match = pattern.exec(header)) !== null) {
            parameters[match[1].toLowerCase()] = match[2].replace(QUOTED_PAIR, '$1');
        }
    }
    const realm = parameters.realm;
    if (!realm) {
        return null;
    } else if (!realm.startsWith(HTTPS_PREFIX)) {
        throw new Error(`the registry names the realm ${realm}, which is not https`);
    } else {
        return {realm, service: parameters.service || ''};
    }
}

export default {
    is_basic_credentials,
    accepts_proxy_token,
    select_scopes,
    parse_challenge,
};

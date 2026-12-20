// Runs the scripts of the proxy in njs of the image of nginx, as the proxy
// does, and prints the result of each call as a JSON list.
//
// /calls.json holds a JSON list of the calls. A call has the following keys:
//
// - `function` is a function of cncf_distribution.js, which the runner calls
//   with `arguments`. Without `function`, the runner calls header_value of
//   credential.js.
// - `arguments` holds the arguments of `function`.
// - `variables` holds the variables of the request for header_value.
// - `secret` is the content of the file of the secret. The runner writes it
//   to a file, and sets the variable normalbox_secret_file to the path of
//   the file. Without `secret`, the file does not exist.
//
// A result is {"value": <value>}, or {"error": <message>, "code": <code>}
// when the function throws.
import fs from 'fs';
import credential from 'credential.js';
import cncf_distribution from 'cncf_distribution.js';

function call_header_value(call, index) {
    const secret_file = `/tmp/secret-${index}`;
    if (call.secret !== undefined) {
        fs.writeFileSync(secret_file, call.secret);
    }
    const variables = Object.assign({}, call.variables, {normalbox_secret_file: secret_file});
    return credential.header_value({variables});
}

function run(call, index) {
    try {
        const value = call.function === undefined
            ? call_header_value(call, index)
            : cncf_distribution[call.function].apply(null, call.arguments);
        return {value};
    } catch (error) {
        return {error: error.message, code: error.code};
    }
}

console.log(JSON.stringify(JSON.parse(fs.readFileSync('/calls.json', 'utf8')).map(run)));

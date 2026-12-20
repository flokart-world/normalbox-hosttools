// Runs header_value of credential.js in njs of the image of nginx, as the
// proxy does, and prints the result of each call as a JSON list.
//
// /calls.json holds a JSON list of the calls. A call has the following keys:
//
//   variables   The variables of the request.
//   secret      The content of the file of the secret. The runner writes it
//               to a file, and sets the variable normalbox_secret_file to the
//               path of the file. Without `secret`, the file does not exist.
//
// A result is {"value": <value>}, or {"error": <message>, "code": <code>}
// when header_value throws.
import fs from 'fs';
import credential from 'credential.js';

function run(call, index) {
    const secret_file = `/tmp/secret-${index}`;
    if (call.secret !== undefined) {
        fs.writeFileSync(secret_file, call.secret);
    }
    const variables = Object.assign({}, call.variables, {normalbox_secret_file: secret_file});
    try {
        return {value: credential.header_value({variables})};
    } catch (error) {
        return {error: error.message, code: error.code};
    }
}

console.log(JSON.stringify(JSON.parse(fs.readFileSync('/calls.json', 'utf8')).map(run)));

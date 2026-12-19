// credential.js runs in njs in the proxy. This runner runs the same module in node.
const {default: credential} = await import(process.env.SCRIPT_URL);
const request = {variables: JSON.parse(process.env.VARIABLES)};
try {
    console.log(JSON.stringify({value: credential.header_value(request)}));
} catch (error) {
    console.log(JSON.stringify({error: error.message, code: error.code}));
}

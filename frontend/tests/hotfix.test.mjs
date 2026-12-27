import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { parse } from 'regexparam';
import ts from 'typescript';

const source = readFileSync(new URL('../src/lib/api-errors.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } });
const { errorMessage } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'));

test('FastAPI detail arrays render useful field-specific messages, never raw input', () => {
  const result = errorMessage({detail:[{loc:['body','password'],msg:'String should have at least 8 characters',input:'private-secret'}, {loc:['body','email'],msg:'Value error, Invalid email'}]},'Fallback');
  assert.equal(result,'Password: String should have at least 8 characters; Email: Invalid email');
  assert.ok(!result.includes('private-secret'));
  assert.ok(!result.includes('[object Object]'));
});
test('plain messages, structured messages and malformed responses', () => {
  assert.equal(errorMessage({detail:'Database schema is not initialized'},'Fallback'),'Database schema is not initialized');
  assert.equal(errorMessage({detail:{msg:'Service unavailable'}},'Fallback'),'Service unavailable');
  assert.equal(errorMessage({detail:{unexpected:true}},'Fallback'),'Fallback');
  assert.equal(errorMessage(null,'Fallback'),'Fallback');
});
test('the therapist directory matches with or without a trailing slash independently of profiles', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url),'utf8');
  const paths = [...app.matchAll(/<Route path="([^"]+)"/g)].map(m=>m[1]);
  const find = url => paths.find(path => parse(path).pattern.test(url));
  assert.equal(find('/app/therapist/children/'),'/app/therapist/children');
  assert.equal(find('/app/therapist/children'),'/app/therapist/children');
  assert.equal(find('/app/therapist/children/abcd'),'/app/therapist/children/:childId');
});

test('canonical child IDs never fall back to a different child; ambiguous legacy names are rejected', async () => {
  const code = readFileSync(new URL('../src/lib/child-routing.ts', import.meta.url), 'utf8');
  const {outputText} = ts.transpileModule(code, {compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ESNext}});
  const {resolveChildRoute} = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'));
  const children = [{id:'one',slug:'alex'},{id:'two',slug:'alex'},{id:'three',slug:'sam'}];
  assert.equal(resolveChildRoute(children,'two').id,'two');
  assert.equal(resolveChildRoute(children,'alex'),null);
  assert.equal(resolveChildRoute(children,'sam').id,'three');
  assert.equal(resolveChildRoute(children,'unknown'),null);
  assert.equal(resolveChildRoute([], 'one'),null);
});


test('invitation field follows backend registration policy, and never blocks caregivers', async () => {
  const source = readFileSync(new URL('../src/lib/registration-policy.ts', import.meta.url), 'utf8');
  const {outputText} = ts.transpileModule(source, {compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ESNext}});
  const {inviteFieldMode} = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'));
  assert.equal(inviteFieldMode('therapist',false),'hidden');
  assert.equal(inviteFieldMode('therapist',true),'required');
  assert.equal(inviteFieldMode('therapist',null),'optional');
  assert.equal(inviteFieldMode('caregiver',true),'hidden');
});

// PP-57 guard against actual CDK-synthesized templates. No AWS calls.
import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import * as cdk from "aws-cdk-lib";
import { PaperPilotStack } from "../lib/paperpilot-stack";
import { IntradayWorkerStack } from "../lib/intraday-worker-stack";

const ACCOUNT = "123456789012";
const REGION = "us-west-2";
const GUARD = path.resolve(__dirname, "..", "..", "..", "scripts", "ci_deploy_guard.py");
const queue = "WorkerExecutionFailures65CF7499";
const current = "WorkerCurrentVersionEventInvokeConfig213850B8";
const latest = "WorkerEventInvokeConfig3C332003";
const alertTable = "FailureAlertBudget6133FE1C";

function clone(x: any) { return JSON.parse(JSON.stringify(x)); }
function detail(name: string, cause?: string) {
  return { Target: { Attribute: "Properties", Name: name }, ...(cause ? { CausingEntity: cause } : {}) };
}
function entry(logical: string, type: string, action: string, names: any[] = [], replacement?: string, policy?: string) {
  return { Type: "Resource", ResourceChange: {
    LogicalResourceId: logical, ResourceType: type, Action: action,
    ...(names.length ? { Scope: ["Properties"], Details: names } : {}),
    ...(replacement ? { Replacement: replacement } : {}),
    ...(policy ? { PolicyAction: policy } : {}),
  } };
}
function fixture(worker: boolean) {
  const stackName = worker ? "PaperPilotIntradayWorker" : "PaperPilot";
  const app = new cdk.App({ outdir: fs.mkdtempSync(path.join(os.tmpdir(), "pp57-synth-")), context: { "aws:cdk:bundling-stacks": [] }});
  const env = { account: ACCOUNT, region: REGION };
  const stack = worker ? new IntradayWorkerStack(app, stackName, {env}) : new PaperPilotStack(app, stackName, {env});
  const assembly = app.synth();
  const tpl = assembly.getStackArtifact(stack.artifactId).template;
  const old = clone(tpl);
  const fn = worker ? "Worker11F36D0F" : "WeeklyPaperTrade22736586";
  const policy = worker ? "WorkerServiceRoleDefaultPolicyAE71B5FA" : "WeeklyPaperTradeServiceRoleDefaultPolicy9491B523";
  const adds = worker ? [queue, "WorkerExecutionFailuresPolicy808D4C30", "WorkerExecutionFailureQueueAlarm17B6F402"] : [alertTable];
  const changes = [entry(fn, "AWS::Lambda::Function", "Modify", [detail("Code")], "False"),
                   entry(policy, "AWS::IAM::Policy", "Modify", [detail("PolicyDocument")], "False")];
  old.Resources[fn].Properties.Code.S3Key = "old-asset.zip";
  // Remove exactly the new statement(s) from the prior policy.
  old.Resources[policy].Properties.PolicyDocument.Statement =
    old.Resources[policy].Properties.PolicyDocument.Statement.filter((s: any) =>
      JSON.stringify(s.Action) !== JSON.stringify(["dynamodb:GetItem", "dynamodb:PutItem"])
      && !(worker && JSON.stringify(s.Resource) === JSON.stringify({"Fn::GetAtt":[queue,"Arn"]})));
  for (const id of adds) {
    changes.push(entry(id, tpl.Resources[id].Type, "Add"));
    delete old.Resources[id];
  }
  if (worker) {
    const nv = Object.keys(tpl.Resources).find(k => tpl.Resources[k].Type === "AWS::Lambda::Version")!;
    const ov = "WorkerCurrentVersion8AEC97EC00000000000000000000000000000000";
    old.Resources[ov] = old.Resources[nv];
    delete old.Resources[nv];
    old.Outputs.PaperWorkerVersion.Value = {"Fn::GetAtt": [ov, "Version"]};
    for (const id of [latest,current])
      old.Resources[id].Properties.DestinationConfig = {"OnFailure": {"Destination": {"Ref":"Notifications87298708"}}};
    old.Resources[current].Properties.Qualifier = {"Fn::GetAtt": [ov, "Version"]};
    changes.push(entry(nv,"AWS::Lambda::Version","Add"), entry(ov,"AWS::Lambda::Version","Remove",[],undefined,"Retain"),
      entry(latest,"AWS::Lambda::EventInvokeConfig","Modify",[detail("DestinationConfig")],"False"),
      entry(current,"AWS::Lambda::EventInvokeConfig","Modify",[detail("Qualifier", nv + ".Version"),detail("DestinationConfig")],"True"));
  }
  const id = `arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/${stackName}/66666666-7777-8888-9999-000000000000`;
  const changeSet = {StackName: stackName, StackId: id,
    ChangeSetId: `arn:aws:cloudformation:${REGION}:${ACCOUNT}:changeSet/paperpilot-ci-57-1/11111111-2222-3333-4444-555555555555`,
    Status:"CREATE_COMPLETE",ExecutionStatus:"AVAILABLE",Parameters:[],Changes:changes};
  return {tpl, old, changeSet, oldStack:{StackId:id, Parameters:[]}, stackName, policy, fn};
}
function guard(f: ReturnType<typeof fixture>) {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),"pp57-guard-"));
  const files=[f.changeSet,f.tpl,f.old,f.oldStack].map((item,i)=>{
    const name=path.join(dir,i+".json");fs.writeFileSync(name,JSON.stringify(item));return name;});
  try {
    const out=execFileSync("python3",[GUARD,"--change-set",f.stackName,files[0],files[1],
      "--account",ACCOUNT,"--previous",files[2],files[3]],{encoding:"utf8"});
    return {ok:true,out};
  } catch(e:any) {return {ok:false,out:String(e.stdout??"")+String(e.stderr??"")};}
}
test("complete one-time PP57 daily and intraday migration passes exact change-set guard",()=>{
  for (const worker of [false,true]) {
    const r=guard(fixture(worker)); assert.equal(r.ok,true,r.out);
  }
});
test("PP57 refuses storage, permissions, public access, retry, code, and unrelated mutations",()=>{
  const changes: Array<[boolean,(f:ReturnType<typeof fixture>)=>void]> = [
    [false,f=>{f.tpl.Resources[alertTable].Properties.TableName="other";}],
    [false,f=>{f.tpl.Resources[alertTable].Properties.TimeToLiveSpecification.Enabled=false;}],
    [false,f=>{delete f.tpl.Resources[alertTable].DeletionPolicy;}],
    [false,f=>{f.tpl.Resources[f.policy].Properties.PolicyDocument.Statement.push({Action:"dynamodb:Scan",Effect:"Allow",Resource:"*"});}],
    [false,f=>{f.tpl.Resources[f.fn].Properties.Environment.Variables.BUDGET="2000";}],
    [false,f=>{f.old.Resources[alertTable]=clone(f.tpl.Resources[alertTable]);}],
    [false,f=>{f.changeSet.Changes=f.changeSet.Changes.filter(x=>x.ResourceChange.LogicalResourceId!==f.fn);}],
    [true,f=>{f.tpl.Resources[queue].Properties.SqsManagedSseEnabled=false;}],
    [true,f=>{f.tpl.Resources.WorkerExecutionFailuresPolicy808D4C30.Properties.PolicyDocument.Statement[0].Effect="Allow";}],
    [true,f=>{f.tpl.Resources[f.policy].Properties.PolicyDocument.Statement.find((x:any)=>JSON.stringify(x.Action)===JSON.stringify(["dynamodb:GetItem","dynamodb:PutItem"])).Resource="*";}],
    [true,f=>{f.tpl.Resources[current].Properties.MaximumRetryAttempts=2;}],
    [true,f=>{f.tpl.Resources[latest].Properties.DestinationConfig.OnFailure.Destination={"Ref":"Notifications87298708"};}],
    [true,f=>{f.tpl.Outputs.PaperWorkerVersion.Value="17";}],
    [true,f=>{f.changeSet.Changes=f.changeSet.Changes.filter(x=>x.ResourceChange.LogicalResourceId!==latest);}],
    [true,f=>{f.tpl.Resources.Injected={Type:"AWS::Lambda::EventSourceMapping",Properties:{}};}],
    [true,f=>{f.tpl.Resources[f.fn].Properties.Environment.Variables.APCA_API_BASE_URL="https://api.alpaca.markets";}],
    [true,f=>{f.tpl.Resources.ScheduleHeartbeatAlarm8852FF3C.Properties.Threshold=0;}],
  ];
  for (const [worker, mutate] of changes) {
    const f=fixture(worker);mutate(f);const r=guard(f);assert.equal(r.ok,false,r.out);
  }
});

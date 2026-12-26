// What the skills page says about an agent and a box.
import { T } from "./i18n";
import type { FoundSkill, SkillAgent, SkillSource } from "./types";

/** Why an agent cannot be given a skill, or null. `name`: the agent, or all of them that have the same reason. */
export function whyNot(agent: SkillAgent, name = agent.name): string | null {
  switch (agent.why) {
    case "cli": return T(`还没查证过怎么把技能交给「${name}」，所以不能勾`, `How to hand skills to ${name} has not been checked yet, so there is no box to tick`);
    case "old": return T(`「${name}」那边的 BrainSwat 太旧，升级以后才能勾`, `BrainSwat on the computer of ${name} is too old; upgrade it first`);
    case "window": return T(`「${name}」在你自己打开的窗口里工作，BrainSwat 没法把技能交过去`, `You opened the window of ${name} yourself; BrainSwat cannot hand skills to it`);
    case "folder": return T(`「${name}」在你自己选的文件夹里当规划者，只从那里读技能，BrainSwat 不往里面放东西`, `${name}: plans in a folder of yours and reads skills only from there; BrainSwat puts nothing into it`);
    default: return null;
  }
}

/** The reasons as sentences, each once, with the agents it is true of. */
export function reasons(agents: SkillAgent[]): string[] {
  const alike = new Map<string, SkillAgent[]>();
  for (const a of agents) if (a.why) alike.set(a.why, [...(alike.get(a.why) ?? []), a]);
  return [...alike.values()].map((all) => `${whyNot(all[0]!, all.map((a) => a.name).join(T("」「", ", ")))!}${T("。", ".")}`);
}

/** A box of a skill the agents find by themselves: it says how things are and cannot be changed here. */
export function fixedWord(skill: FoundSkill, agent: SkillAgent): string {
  const reads = skill.agents[agent.agent_id];
  if (reads === true) return T(`${agent.name} 自己会读到，这里改不了`, `${agent.name} finds it by itself; that cannot be changed here`);
  if (reads === false && skill.kind === "home" && !agent.here) return T(`${agent.name} 在另一台电脑上，读不到这里的`, `${agent.name} is on another computer and cannot read what is here`);
  if (reads === false) return T(`${agent.name} 不会读到`, `${agent.name} does not find it`);
  return T(`不清楚 ${agent.name} 读不读得到，没查证过`, `Whether ${agent.name} finds it has not been checked`);
}

export function cameFrom(source: SkillSource): string {
  const at = source.folder ? ` · ${source.folder}` : "";
  if (source.kind === "git") return `${source.url}${at} · ${(source.commit ?? "").slice(0, 7)}`;
  if (source.kind === "project") return T(`这个项目的代码${at}`, `This project's code${at}`);
  return `${source.path}${at}`;
}

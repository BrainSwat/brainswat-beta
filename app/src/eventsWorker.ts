// The worker that holds the one event stream of all windows. No dot in its name: the server gives out no built file named like that.
import { hub } from "./stream";

const join = hub();
addEventListener("connect", (e) => join((e as MessageEvent).ports[0]!));

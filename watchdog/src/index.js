import { watch } from "./watch.js";

export default {
  async scheduled(event, env) {
    await watch(env);
  },
};

// Web Awesome 3.16's offline subset exports the registry from this shared chunk.
import { getIconLibrary, registerIconLibrary } from "../vendor/webawesome/chunks/chunk.GQC6SCH2.js";

// Register before components upgrade. The built-in data: URLs cannot be fetched under our CSP.
const system = getIconLibrary("system");
const localIcons = new Set(["check", "chevron-down", "chevron-right", "xmark"]);
registerIconLibrary("system", {
  ...system,
  resolver(name, ...args) {
    return localIcons.has(name) ? `/icons/${name}.svg` : system.resolver(name, ...args);
  }
});

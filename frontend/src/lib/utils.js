import { clsx } from "clsx";
import { twMerge } from "tailwind-merge";

// Standard shadcn/ui class-name helper. This file (like lib/api.js) was
// being swallowed by the "lib/" rule in .gitignore, which broke the build
// with "Can't resolve '../../lib/utils'".
export function cn(...inputs) {
  return twMerge(clsx(inputs));
}

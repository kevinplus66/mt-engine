import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

const eslintConfig = defineConfig([
  ...nextVitals,
  ...nextTs,
  {
    files: ["app/**/*.{ts,tsx}", "components/**/*.{ts,tsx}", "hooks/**/*.{ts,tsx}", "lib/**/*.{ts,tsx}"],
    rules: {
      "@typescript-eslint/no-explicit-any": "error",
      "no-restricted-imports": [
        "error",
        {
          patterns: [
            {
              group: ["../*", "../../*", "../../../*"],
              message: "Use the @/* import alias instead of parent-relative imports.",
            },
          ],
        },
      ],
    },
  },
  {
    files: ["hooks/**/*.{ts,tsx}"],
    rules: {
      "no-restricted-imports": [
        "error",
        {
          paths: [
            {
              name: "@/lib/api/generated",
              message: "Import typed API aliases from @/lib/api-models or @/lib/types instead of @/lib/api/generated directly.",
            },
          ],
          patterns: [
            {
              group: ["../*", "../../*", "../../../*"],
              message: "Use the @/* import alias instead of parent-relative imports.",
            },
          ],
        },
      ],
    },
  },
  {
    files: ["app/**/*.{ts,tsx}", "components/**/*.{ts,tsx}"],
    rules: {
      "no-restricted-imports": [
        "error",
        {
          paths: [
            {
              name: "swr",
              message: "Put SWR data hooks under frontend/hooks/ instead of importing swr directly in pages or UI components.",
            },
            {
              name: "@/lib/api/generated",
              message: "Import typed API aliases from @/lib/api-models or @/lib/types instead of @/lib/api/generated directly.",
            },
          ],
          patterns: [
            {
              group: ["../*", "../../*", "../../../*"],
              message: "Use the @/* import alias instead of parent-relative imports.",
            },
          ],
        },
      ],
      "no-restricted-globals": [
        "error",
        {
          name: "fetch",
          message: "Use hooks under frontend/hooks/ or helpers under frontend/lib/ instead of calling fetch() inside UI components.",
        },
      ],
      "no-restricted-syntax": [
        "error",
        {
          selector:
            "CallExpression[callee.object.name=/^(window|globalThis)$/][callee.property.name='fetch']",
          message: "Use hooks under frontend/hooks/ or helpers under frontend/lib/ instead of calling fetch() inside UI components.",
        },
      ],
    },
  },
  // Override default ignores of eslint-config-next.
  globalIgnores([
    // Default ignores of eslint-config-next:
    ".next/**",
    "out/**",
    "build/**",
    "next-env.d.ts",
  ]),
]);

export default eslintConfig;

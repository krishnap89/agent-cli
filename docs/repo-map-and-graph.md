# Repo map and code graph

## Repo map
A ranked outline of the codebase (files, classes, functions, line numbers).

- `agent` does not build it at startup. Run `/map [query]` to build it, print it
  and add it to the model's context for the rest of the session (history is
  kept); run it again to refresh. The query only focuses what is printed.
  Without /map, the repo_map, outline and dependency_graph tools still index
  when the model calls them, and so do /micro, /analyze, /test-gen and /doc.
- `coder` and `agent-ui` build it at startup; /map shows it.
- `agent --map "query"` (or `--map ""`) builds it, prints it and exits.

Cached in .agent-cache/ (add it to .gitignore). AGENT_MAP=0 keeps it out of the
prompt, AGENT_MAP_CHARS (default 4000) sets its size.

Kotlin, Swift and Java are parsed with tree-sitter when the optional grammars are
installed (`pip install ".[treesitter]"`), which gives exact classes, methods,
constructors and fields; without them a regex fallback is used, which can mistake
calls or enum constants for definitions. Installing or removing a grammar
re-indexes the cache automatically.

TypeScript and JavaScript use the code graph's own parser (no extra install). The
map lists classes, interfaces, enums, type aliases, namespaces, functions,
arrow-function `const`s and object-literal modules (`export const api = { … }`), plus
their methods, accessors and constructors, with `export` / `export default`
shown. Local functions and member fields are left out. Only the names a file
exports (or, for a script without imports/exports, all of its top-level names) count
as things other files can depend on. `.vue` files still use the regex patterns.

## Code graph (`agent graph`, Kotlin / Android, Swift / iOS, TypeScript / JavaScript)
A resolved graph of a Kotlin Android project: classes, functions, properties,
Gradle modules and resources, linked by `contains`, `imports`, `calls`,
`inherits`, `injects` (@Inject constructors/fields, `by viewModels()`/`inject()`),
`uses_type`, `overrides`, `depends_on` (Gradle `project(...)`) and `references`
(`R.layout`/`R.id`/... and ViewBinding classes → res XML; layouts and the manifest
→ classes). Pure Python: its own Kotlin and Swift tokenizers/parsers, no tree-sitter.

Swift / iOS works the same way. Modules come from Xcode targets
(`project.pbxproj`, including Xcode 16 synchronized folders) and `Package.swift`
targets, with `depends_on` from target dependencies and package products; without
either, the whole project is one module. `extension Foo` adds members and
conformances to `Foo` (extensions of `String`, `UIView`, … behave like extension
functions), overloads are told apart by argument labels (`select(_:)` vs
`select(id:)` — ids carry them), and methods that implement a protocol requirement
get an inferred `overrides`, so `callers` follows calls made through the protocol.
`injects` covers `@EnvironmentObject`/`@StateObject`/`@ObservedObject`,
Factory/Resolver `@Injected`/`@Inject` and Swinject's `resolve(Foo.self)`.
`references` links `UIImage(named:)`, `Image(_:)`, `UIColor(named:)`,
`NSLocalizedString`, `Text("key")`, storyboard ids and R.swift to asset-catalog
entries, `.strings`/`.xcstrings` keys and storyboards; storyboards/xibs link to their
`customClass` classes and `@IBAction`s, and Info.plist to `$(PRODUCT_MODULE_NAME).X`
classes. Pods, Carthage, DerivedData and `.build` are skipped.

TypeScript and JavaScript (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.d.ts`)
work the same way, JSX included. Every file is its own namespace, so ids start with
its path without the extension (`src/api/user.UserApi.load`), and imports are
resolved the way the compiler does it: relative paths (a `./x.js` import also finds
`x.ts`), tsconfig/jsconfig `paths` and `baseUrl` (with comments, trailing commas and
`extends` handled), and workspace packages by their `package.json` name. For those,
`main`/`types`/`exports` paths that point at `dist/` or `lib/` are mapped back to
`src/`. An import is then followed through barrel files (`export * from`,
`export { a as b } from`, `export * as ns`), default exports and CommonJS
(`require`, `module.exports = { … }`, `exports.x = …`) to the declaration it names.
`import * as ns` makes `ns.fn()` and `ns.sub.fn()` resolvable. Workspace packages
become modules, with `depends_on` taken from `dependencies` on each other.
Besides classes, interfaces, enums, type aliases, namespaces and functions, the
graph has arrow functions assigned to a `const` or a class field, object-literal
modules (`export const api = { load() {…} }`) and top-level code (`<module>`, which
covers Express routes and Jest `describe`/`it` bodies). `<UserCard … />` is a call of
`UserCard`, and `onClick={handleClick}` is a reference to `handleClick`. A bare call
never resolves to a class member (that takes `this.`), and a name that is neither
local nor imported only matches globals declared in scripts such as `.d.ts` files.
`injects` covers constructor parameters of `@Injectable`/`@Component`/`@Controller`/…
classes (Angular, NestJS, InversifyJS, tsyringe) and Angular's `inject(Foo)`.
Methods that implement an interface or redefine a base-class method get an
inferred `overrides`, with or without the `override` keyword. `node_modules`,
`dist`, `build`, `.next`, `.turbo` and other build outputs are skipped, as are
`*.min.js` files. Vue and Svelte single-file components are not parsed.

    agent graph build [--force]          # index + stats (load time, cache size, call-resolution rate)
    agent graph callers UserRepository.load
    agent graph callees MainActivity.onCreate
    agent graph path MainActivity UserCache [--max-depth 6] [--kinds calls,injects]
    agent graph explain UserRepository
    agent graph impact core/data/src/main/java/com/example/data/UserRepository.kt
    agent graph query "user cache"
    agent graph callers "UserListViewModel.select(_:)"   # Swift: labels pick an overload
    agent graph impact packages/core/src/cache.ts        # TS: through barrels into other workspace packages
    agent graph audit [--limit 20] [--no-explain]       # dead code, near-duplicates, untested risky files

`audit` ranks three kinds of finding on one score, roughly "lines at stake":
`dead` functions with no callers, references or overrides (framework entry
points such as `override`/`open` members, `onCreate`, `viewDidLoad`, `@Test`,
`@IBAction`, `@Preview` and interface requirements are skipped; score = lines);
`dup` pairs of function bodies at least 85% alike by tokens (score = smaller body's
lines x similarity x 1.5); and `untested` code files no test reaches through the
graph, weighted by how many other files depend on them and how much they branch
(score = 3 x dependents + branches / 2 + lines / 100). Only the top 5 go to the
model, with their code, to judge whether each is real and name the smallest fix;
`--no-explain` skips the model.

Symbols can be full ids, `Class.member` or bare names. Output is plain text with
`path:line` and is capped by `--budget` (default 4000 chars, `AGENT_GRAPH_CHARS`).
Each edge says how it was found: `extracted` (scope, imports), `inferred` (via a
receiver's declared type, or a unique project-wide name) or `ambiguous` (several
candidates, all kept), with a confidence. When the receiver type is unknown, calls to
names the standard library uses everywhere (`map`, `filter`, `getString`, ...) are left
unresolved rather than guessed.

Per-file parse results are cached in `.agent-cache/codegraph.json`, re-parsed by
mtime/size; the graph itself is resolved in memory on each load (about 0.1 s
for ~700 files). Storage sits behind `graph.store.FactStore`, so it can be swapped
for SQLite. On Kotlin, Swift and TypeScript/JavaScript repos the repo map is ranked with PageRank over the graph's
call/inherit/inject edges (files without such edges keep the identifier-based
ranking); `AGENT_GRAPH_RANK=0` turns that off.

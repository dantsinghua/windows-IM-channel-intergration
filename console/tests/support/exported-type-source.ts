import { dirname } from 'node:path'
import ts from 'typescript'

/** Read declarations reachable through the public API, including barrel re-exports. */
export function readExportedTypeSource(entry: string): string {
  const config = ts.findConfigFile(dirname(entry), ts.sys.fileExists)
  if (!config) throw new Error('TypeScript configuration not found')
  const project = ts.getParsedCommandLineOfConfigFile(config, {}, {
    ...ts.sys,
    onUnRecoverableConfigFileDiagnostic(diagnostic) {
      throw new Error(ts.flattenDiagnosticMessageText(diagnostic.messageText, '\n'))
    },
  })
  if (!project) throw new Error('Unable to resolve TypeScript configuration')
  const program = ts.createProgram([entry], project.options)
  const source = program.getSourceFile(entry)
  const checker = program.getTypeChecker()
  const entrySymbol = source && checker.getSymbolAtLocation(source)
  if (!entrySymbol) throw new Error('Unable to resolve public model exports')

  const declarations: string[] = []
  for (const symbol of checker.getExportsOfModule(entrySymbol)) {
    const target = symbol.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(symbol) : symbol
    for (const decl of target.getDeclarations() ?? []) {
      if (ts.isInterfaceDeclaration(decl) || ts.isTypeAliasDeclaration(decl)) {
        const text = decl.getText()
        const start = decl.name.getStart() - decl.getStart()
        const end = start + decl.name.getWidth()
        const exported = decl.modifiers?.some(mod => mod.kind === ts.SyntaxKind.ExportKeyword)
        // Preserve the public binding when the entry re-exports a type under another name.
        declarations.push((exported ? '' : 'export ') + text.slice(0, start) + symbol.name + text.slice(end))
      }
    }
  }
  return declarations.join('\n')
}

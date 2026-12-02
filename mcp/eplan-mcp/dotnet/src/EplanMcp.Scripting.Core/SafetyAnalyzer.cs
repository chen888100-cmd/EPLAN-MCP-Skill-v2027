using System;
using System.Collections.Generic;
using System.Linq;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;
using Diag = EplanMcp.Contracts.Diagnostic;

namespace EplanMcp.Scripting.Core
{
    /// <summary>
    /// Compile-time checks on script code. A script is C# running in-process with the user's
    /// rights, so this cannot be a security boundary: it is a speed bump that catches the common
    /// mistakes (writing to a real project, changing which projects are open, unbounded loops).
    /// </summary>
    public static class SafetyAnalyzer
    {
        public const string StrictSandboxEnvVar = "EPLAN_MCP_SANDBOX_STRICT";

        public static bool IsStrictSandboxEnabled()
        {
            var raw = Environment.GetEnvironmentVariable(StrictSandboxEnvVar);
            if (string.IsNullOrWhiteSpace(raw)) return true;
            raw = raw.Trim();
            return !(string.Equals(raw, "0", StringComparison.OrdinalIgnoreCase)
                || string.Equals(raw, "false", StringComparison.OrdinalIgnoreCase)
                || string.Equals(raw, "off", StringComparison.OrdinalIgnoreCase)
                || string.Equals(raw, "no", StringComparison.OrdinalIgnoreCase));
        }

        /// <summary>Calls that change which projects are open, start processes or delete files.
        /// Allowed only with an explicit <c>// @unsafe</c> header.</summary>
        private static readonly (string type, string[] members)[] Denied =
        {
            ("Eplan.EplApi.DataModel.ProjectManager", new[] { "OpenProject", "CreateProject", "RemoveProject", "CopyProject", "UpgradeProjectDatabase" }),
            ("Eplan.EplApi.DataModel.Project", new[] { "Close", "Remove" }),
            ("System.Diagnostics.Process", new[] { "*" }),
            ("System.IO.File", new[] { "Delete", "Move", "Replace" }),
            ("System.IO.Directory", new[] { "Delete", "Move" }),
            ("System.Environment", new[] { "Exit", "FailFast" }),
        };

        /// <summary>Namespaces blocked in strict sandbox mode (blocks HttpClient, Sockets, P/Invoke,
        /// dynamic IL emission and Windows registry access).</summary>
        private static readonly string[] StrictDeniedNamespacePrefixes =
        {
            "System.Net",
            "System.Runtime.InteropServices",
            "System.Reflection.Emit",
            "Microsoft.Win32",
        };

        /// <summary>Exact full CLR type names blocked in strict sandbox mode (both calls and construction).
        /// Pure in-memory helpers (Path, MemoryStream, StringReader/StringWriter) stay allowed.</summary>
        private static readonly HashSet<string> StrictDeniedTypes = new HashSet<string>(StringComparer.Ordinal)
        {
            "System.Diagnostics.Process",
            "System.Diagnostics.ProcessStartInfo",
            "System.IO.File",
            "System.IO.FileInfo",
            "System.IO.Directory",
            "System.IO.DirectoryInfo",
            "System.IO.FileStream",
            "System.IO.StreamReader",
            "System.IO.StreamWriter",
            "System.IO.DriveInfo",
            "System.IO.FileSystemWatcher",
            "System.IO.FileSystemInfo",
            "System.Reflection.Assembly",
            "System.Runtime.Loader.AssemblyLoadContext",
            "System.AppDomain",
            "System.Runtime.CompilerServices.Unsafe",
        };

        /// <summary>Specific reflective/mutation entrypoints blocked in strict sandbox mode.
        /// Note System.Object.GetType() is NOT on System.Type and remains allowed.</summary>
        private static readonly (string type, string[] members)[] StrictDeniedMembers =
        {
            ("System.Type", new[] { "GetType", "InvokeMember", "GetTypeFromProgID", "GetTypeFromCLSID" }),
            ("System.Activator", new[] { "CreateInstance", "CreateInstanceFrom", "CreateComInstanceFrom" }),
            ("System.Reflection.MethodBase", new[] { "Invoke" }),
            ("System.Reflection.FieldInfo", new[] { "SetValue", "SetValueDirect" }),
            ("System.Reflection.PropertyInfo", new[] { "SetValue" }),
            ("System.Delegate", new[] { "CreateDelegate", "DynamicInvoke" }),
            ("System.Environment", new[] { "SetEnvironmentVariable" }),
        };

        /// <summary>Method-name prefixes on <c>Eplan.*</c> types that change data. Used only in
        /// read-only mode, together with assignments to EPLAN properties and indexers.</summary>
        private static readonly string[] WriteVerbs =
        {
            "Create", "Remove", "Delete", "Set", "Lock", "SmartLock", "Store", "Move", "Rename", "Insert",
            "Paste", "Update", "Apply", "Assign", "Place", "Import", "Execute", "Copy", "Add", "Clear",
            "Generate", "Renumber", "Translate", "Synchronize", "Upgrade", "Reset", "DockText",
            "Save", "Change", "Edit", "Replace", "Convert", "Unlock", "Write", "Merge", "Close", "Open",
        };

        /// <summary>Ways to reach a project other than ctx.Project. A writing script may not use
        /// them: the write gate checks only the TARGET project is a scratch clone, so a writing
        /// script must stay inside it (D7). Actions run by name act on whatever project EPLAN
        /// picks, so the action runners count too.</summary>
        private static readonly string[] OtherProjectTypes =
        {
            "Eplan.EplApi.DataModel.ProjectManager",
            "Eplan.EplApi.HEServices.SelectionSet",
            "Eplan.EplApi.ApplicationFramework.CommandLineInterpreter",
            "Eplan.EplApi.ApplicationFramework.ActionManager",
        };

        /// <param name="readOnly">True when the run may not write: no assignments to EPLAN
        /// properties and no EPLAN method whose name starts with a write verb. False (a writing
        /// run): the script may not reach any project but ctx.Project.</param>
        /// <param name="scriptTrees">The trees to check: the script's own code. Helper libraries
        /// passed with a script are reviewed library code and are not checked. Null checks all.</param>
        public static List<Diag> Check(CSharpCompilation compilation, bool readOnly, bool allowUnsafe,
            IEnumerable<SyntaxTree>? scriptTrees = null, bool? strictSandbox = null)
        {
            var found = new List<Diag>();
            bool strict = strictSandbox ?? IsStrictSandboxEnabled();
            foreach (var tree in scriptTrees ?? compilation.SyntaxTrees)
            {
                var model = compilation.GetSemanticModel(tree);
                var root = tree.GetRoot();

                foreach (var inv in root.DescendantNodes().OfType<InvocationExpressionSyntax>())
                {
                    if (!(model.GetSymbolInfo(inv).Symbol is IMethodSymbol m)) continue;
                    var type = m.ContainingType?.ToDisplayString() ?? "";
                    if (!allowUnsafe && IsDenied(m.ContainingType, m.Name))
                        found.Add(Make("EMCP001", inv, $"{type}.{m.Name} is not allowed in scripts (it changes open projects, processes or files). Add '// @unsafe' only if you really mean it."));
                    else if (!allowUnsafe && strict && IsStrictDeniedCall(m.ContainingType, m.Name))
                        found.Add(Make("EMCP001", inv, $"{type}.{m.Name} is blocked by strict sandbox ({StrictSandboxEnvVar}=1). Use '// @unsafe' in a saved library script or set {StrictSandboxEnvVar}=0 if trusted."));
                    else if (readOnly && IsEplan(type) && IsWriteVerb(m.Name))
                        found.Add(Make("EMCP002", inv, $"{type}.{m.Name} looks like a write, and this run is read-only. Writes need a scratch clone (or a saved script with confirmation on a real project) and '// @writes true'."));
                }

                if (!allowUnsafe && strict)
                {
                    foreach (var oc in root.DescendantNodes().OfType<BaseObjectCreationExpressionSyntax>())
                    {
                        var createdType = (model.GetSymbolInfo(oc).Symbol as IMethodSymbol)?.ContainingType
                            ?? model.GetTypeInfo(oc).Type as INamedTypeSymbol;
                        if (createdType != null && IsStrictDeniedType(createdType))
                        {
                            found.Add(Make("EMCP001", oc, $"Constructing {createdType.ToDisplayString()} is blocked by strict sandbox ({StrictSandboxEnvVar}=1)."));
                        }
                    }

                    foreach (var ma in root.DescendantNodes().OfType<MemberAccessExpressionSyntax>())
                    {
                        if (ma.Parent is InvocationExpressionSyntax inv && inv.Expression == ma) continue;
                        var sym = model.GetSymbolInfo(ma).Symbol;
                        if (sym?.ContainingType != null && IsStrictDeniedType(sym.ContainingType))
                        {
                            found.Add(Make("EMCP001", ma, $"Accessing {sym.ContainingType.ToDisplayString()}.{sym.Name} is blocked by strict sandbox ({StrictSandboxEnvVar}=1)."));
                        }
                    }
                }

                // new SomeEplanType(...) is fine for readers (finders, filters, LockingStep), so only
                // the explicit write verbs and assignments are checked.
                if (readOnly)
                {
                    // Plain and compound assignments (=, +=, ...), and ++ / --.
                    var writes = root.DescendantNodes().OfType<AssignmentExpressionSyntax>().Select(a => (node: (SyntaxNode)a, target: a.Left))
                        .Concat(root.DescendantNodes().OfType<PrefixUnaryExpressionSyntax>().Where(IsIncrement).Select(u => (node: (SyntaxNode)u, target: u.Operand)))
                        .Concat(root.DescendantNodes().OfType<PostfixUnaryExpressionSyntax>().Where(IsIncrement).Select(u => (node: (SyntaxNode)u, target: u.Operand)));
                    foreach (var (node, left) in writes)
                    {
                        var target = model.GetSymbolInfo(left).Symbol;
                        var owner = target?.ContainingType?.ToDisplayString() ?? "";
                        if ((target is IPropertySymbol || target is IFieldSymbol) && IsEplan(owner) && !IsHarmlessSetting(owner, target!.Name))
                            found.Add(Make("EMCP002", node, $"Assigning {owner}.{target!.Name} is a write, and this run is read-only."));
                    }
                }

                if (!readOnly && !allowUnsafe)
                {
                    foreach (var name in root.DescendantNodes().OfType<SimpleNameSyntax>())
                    {
                        var sym = model.GetSymbolInfo(name).Symbol;
                        var type = sym as ITypeSymbol ?? sym?.ContainingType;
                        var hit = TypeAndBases(type).FirstOrDefault(t => OtherProjectTypes.Contains(t));
                        if (hit != null)
                        {
                            found.Add(Make("EMCP004", name, $"A writing script may only touch ctx.Project; {hit} can reach other open projects or run actions on them. Use ctx.Project."));
                            break;
                        }
                    }
                }

                // dynamic dispatch binds at run time, so no other check here can see what it calls.
                if (!allowUnsafe)
                {
                    var dyn = root.DescendantNodes().OfType<ExpressionSyntax>()
                        .FirstOrDefault(e => model.GetTypeInfo(e).Type?.TypeKind == TypeKind.Dynamic);
                    if (dyn != null)
                        found.Add(Make("EMCP005", dyn, "'dynamic' is not allowed in scripts: calls through it bypass the safety check. Use the EPLAN types directly."));

                    var unsafeNode = root.DescendantNodes().FirstOrDefault(IsUnsafeNode);
                    if (unsafeNode != null)
                        found.Add(Make("EMCP006", unsafeNode, "'unsafe' code, pointers and stackalloc are not allowed in scripts."));
                    else
                    {
                        var unsafeTok = root.DescendantTokens().FirstOrDefault(t => t.IsKind(SyntaxKind.UnsafeKeyword));
                        if (unsafeTok.IsKind(SyntaxKind.UnsafeKeyword) && unsafeTok.Parent != null)
                            found.Add(Make("EMCP006", unsafeTok.Parent, "'unsafe' modifier is not allowed in scripts."));
                    }

                    var externTok = root.DescendantTokens().FirstOrDefault(t => t.IsKind(SyntaxKind.ExternKeyword));
                    if (externTok.IsKind(SyntaxKind.ExternKeyword) && externTok.Parent != null)
                        found.Add(Make("EMCP007", externTok.Parent, "'extern' P/Invoke declarations are not allowed in scripts."));
                    else
                    {
                        var pinvokeAttr = root.DescendantNodes().OfType<AttributeSyntax>()
                            .FirstOrDefault(a => IsDisallowedPInvokeAttribute(a, model));
                        if (pinvokeAttr != null)
                            found.Add(Make("EMCP007", pinvokeAttr, "P/Invoke attributes (DllImport/LibraryImport/UnmanagedCallersOnly) are not allowed in scripts."));
                    }
                }

                foreach (var loop in root.DescendantNodes().Where(IsUnboundedLoop))
                    if (!loop.DescendantNodes().OfType<InvocationExpressionSyntax>().Any(CallsBudgetCheck))
                        found.Add(Make("EMCP003", loop, "Unbounded loop without ctx.Budget.Check(): a script that never ends freezes EPLAN and cannot be stopped. Call ctx.Budget.Check() inside the loop."));
            }
            return found;
        }

        /// <summary>Denied on the declaring type or any of its base types, so a derived type does
        /// not hide a denied member.</summary>
        private static bool IsDenied(INamedTypeSymbol? type, string member)
        {
            var names = TypeAndBases(type).ToList();
            return Denied.Any(d => names.Contains(d.type) && (d.members.Contains("*") || d.members.Contains(member)));
        }

        private static bool IsStrictDeniedCall(INamedTypeSymbol? type, string member)
        {
            if (IsStrictDeniedType(type)) return true;
            var names = TypeAndBases(type).ToList();
            return StrictDeniedMembers.Any(d => names.Contains(d.type) && d.members.Contains(member));
        }

        private static bool IsStrictDeniedType(INamedTypeSymbol? type)
        {
            if (type == null) return false;
            foreach (var name in TypeAndBases(type))
            {
                if (StrictDeniedTypes.Contains(name)) return true;
                if (StrictDeniedNamespacePrefixes.Any(p =>
                        name.Equals(p, StringComparison.Ordinal)
                        || name.StartsWith(p + ".", StringComparison.Ordinal)))
                    return true;
            }
            return false;
        }

        private static bool IsUnsafeNode(SyntaxNode n) =>
            n is UnsafeStatementSyntax
            || n is FixedStatementSyntax
            || n is PointerTypeSyntax
            || n is StackAllocArrayCreationExpressionSyntax
            || n is ImplicitStackAllocArrayCreationExpressionSyntax;

        private static bool IsDisallowedPInvokeAttribute(AttributeSyntax attr, SemanticModel model)
        {
            var t = model.GetTypeInfo(attr).Type?.OriginalDefinition.ToDisplayString() ?? "";
            if (t == "System.Runtime.InteropServices.DllImportAttribute"
                || t == "System.Runtime.InteropServices.LibraryImportAttribute"
                || t == "System.Runtime.InteropServices.UnmanagedCallersOnlyAttribute")
                return true;
            var raw = attr.Name.ToString();
            return raw.EndsWith("DllImport", StringComparison.Ordinal)
                || raw.EndsWith("DllImportAttribute", StringComparison.Ordinal)
                || raw.EndsWith("LibraryImport", StringComparison.Ordinal)
                || raw.EndsWith("LibraryImportAttribute", StringComparison.Ordinal);
        }

        private static IEnumerable<string> TypeAndBases(ITypeSymbol? type)
        {
            for (var t = type; t != null; t = t.BaseType)
                yield return t.OriginalDefinition.ToDisplayString();
        }

        private static bool IsIncrement(ExpressionSyntax e) =>
            e.IsKind(SyntaxKind.PreIncrementExpression) || e.IsKind(SyntaxKind.PreDecrementExpression)
            || e.IsKind(SyntaxKind.PostIncrementExpression) || e.IsKind(SyntaxKind.PostDecrementExpression);

        private static bool IsEplan(string type) => type.StartsWith("Eplan.", StringComparison.Ordinal);

        private static bool IsWriteVerb(string name) => WriteVerbs.Any(v => name.StartsWith(v, StringComparison.Ordinal));

        // Settings on helper objects that only shape a read.
        private static bool IsHarmlessSetting(string owner, string member) =>
            owner.EndsWith(".SelectionSet", StringComparison.Ordinal) && member == "LockSelectionByDefault";

        private static bool IsUnboundedLoop(SyntaxNode n) => n switch
        {
            WhileStatementSyntax w => w.Condition.IsKind(SyntaxKind.TrueLiteralExpression),
            DoStatementSyntax d => d.Condition.IsKind(SyntaxKind.TrueLiteralExpression),
            ForStatementSyntax f => f.Condition == null,
            _ => false,
        };

        private static bool CallsBudgetCheck(InvocationExpressionSyntax inv) =>
            inv.Expression is MemberAccessExpressionSyntax ma && ma.Name.Identifier.ValueText == "Check"
            && ma.Expression.ToString().EndsWith("Budget", StringComparison.Ordinal);

        private static Diag Make(string id, SyntaxNode node, string message)
        {
            var span = node.GetLocation().GetMappedLineSpan();
            return new Diag
            {
                Id = id,
                Severity = "error",
                File = span.Path ?? "",
                Line = span.StartLinePosition.Line + 1,
                Col = span.StartLinePosition.Character + 1,
                Message = message,
                Snippet = node.ToString().Split('\n')[0].Trim(),
            };
        }
    }
}

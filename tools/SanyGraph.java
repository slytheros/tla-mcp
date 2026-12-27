// SANY 1.7.4 exposes InstanceNode.substs only within this package.
package tla2sany.semantic;

import java.io.BufferedWriter;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Base64;
import java.util.HashSet;
import java.util.Set;
import java.util.StringJoiner;
import tla2sany.drivers.SANY;
import tla2sany.modanalyzer.SpecObj;
import tla2sany.st.Location;
import tla2sany.st.TreeNode;
import util.SimpleFilenameToStream;

/** Emit a stream of declarations and edges, without expanding the semantic DAG into a tree. */
public final class SanyGraph implements ASTConstants {
    private final BufferedWriter output;
    private final Set<Integer> declared = new HashSet<>();
    private final Set<Integer> visited = new HashSet<>();
    private int records;

    private SanyGraph(BufferedWriter output) {
        this.output = output;
    }

    private void write(Object... fields) throws IOException {
        for (int i = 0; i < fields.length; i++) {
            if (i > 0) output.write('\t');
            String value = String.valueOf(fields[i]);
            if (value.indexOf('\t') >= 0 || value.indexOf('\n') >= 0 || value.indexOf('\r') >= 0) {
                throw new IOException("Invalid graph field");
            }
            output.write(value);
        }
        output.newLine();
        records++;
    }

    private static String span(SemanticNode node) {
        return span(node.getLocation());
    }

    private static String span(Location location) {
        int[] c = location.getCoordinates();
        if (c[0] <= 0 || c[1] <= 0 || c[2] < c[0] || c[3] <= 0) return "";
        return location.source() + ":" + c[0] + ":" + c[1] + ":" + c[2] + ":" + c[3];
    }

    // Only immediate syntax children are candidates. Searching the expression for
    // a spelling can pick an operator belonging to a nested application instead.
    private static String operatorSite(OpApplNode app) {
        TreeNode tree = app.getTreeNode();
        if (tree == null) return "";
        if ("N_OpApplication".equals(tree.getImage())) {
            TreeNode[] call = tree.heirs();
            if (call == null || call.length != 2 || !"N_GeneralId".equals(call[0].getImage())
                    || !"N_OpArgs".equals(call[1].getImage())) return "";
            tree = call[0];
        }
        String syntax = tree.getImage();
        int index = switch (syntax) {
            case "N_InfixExpr", "N_PostfixExpr", "N_FcnAppl", "N_RecordComponent" -> 1;
            case "N_PrefixExpr", "N_BoundedQuant", "N_UnboundQuant", "N_UnboundedQuant", "N_IfThenElse" -> 0;
            case "N_GeneralId" -> 1;
            default -> -1;
        };
        if (index < 0) return "";
        TreeNode[] children = tree.heirs();
        if (children == null || children.length <= index || children[index] == null) return "";
        TreeNode token = children[index];
        if (syntax.equals("N_GeneralId") && !app.getOperator().getName().toString().contains("!")) return "";
        if (token.getImage().startsWith("N_Gen")) {
            TreeNode[] parts = token.heirs();
            if (parts == null || parts.length != 2 || parts[1] == null) return "";
            token = parts[1];
        }
        return span(token.getLocation());
    }

    private static TreeNode selectedTheorem(OpApplNode app) {
        if (!(app.subExpressionOf instanceof ThmOrAssumpDefNode step) || !step.isTheorem()
                || !"LAMBDA".equals(app.getOperator().getName().toString())) return null;
        TreeNode syntax = app.getTreeNode();
        if (syntax == null || !"N_GeneralId".equals(syntax.getImage())) return null;
        TreeNode[] parts = syntax.heirs();
        if (parts == null || parts.length != 2 || !"N_IdPrefix".equals(parts[0].getImage())
                || !"N_OpArgs".equals(parts[1].getImage())) return null;
        TreeNode[] prefix = parts[0].heirs();
        if (prefix == null || prefix.length == 0) return null;
        StringJoiner name = new StringJoiner("!");
        TreeNode member = null;
        for (TreeNode element : prefix) {
            if (!"N_IdPrefixElement".equals(element.getImage())) return null;
            TreeNode[] label = element.heirs();
            if (label == null || label.length != 2 || !"!".equals(label[1].getImage())) return null;
            member = label[0];
            name.add(member.getImage());
        }
        return step.getName().toString().equals(name.toString()) ? member : null;
    }

    private static String kind(SemanticNode node) {
        if (node instanceof ThmOrAssumpDefNode def) {
            return def.isTheorem() ? "TheoremDefNode" : "AssumeDef";
        }
        return switch (node.getKind()) {
            case BuiltInKind -> "BuiltInKind";
            case UserDefinedOpKind, ModuleInstanceKind -> "UserDefinedOpKind";
            default -> node.getClass().getSimpleName();
        };
    }

    private void declare(LevelNode node) throws IOException {
        if (!declared.add(node.getUid())) return;
        SymbolNode symbol = node instanceof SymbolNode s ? s : null;
        write("entry", node.getUid(), kind(node), symbol == null ? "" : symbol.getName(),
              symbol == null ? 0 : symbol.getArity(), node.level, node.getKind(), span(node));
        LevelNode origin = null;
        if (node instanceof OpDefNode op) origin = op.getSource();
        if (node instanceof ThmOrAssumpDefNode def) origin = def.getSource();
        if (origin != null && origin != node) {
            write("origin", node.getUid(), origin.getUid());
            String name = symbol.getName().toString();
            if (name.indexOf('!') != name.lastIndexOf('!')) {
                LevelNode body = node instanceof OpDefNode op ? op.getBody() : ((ThmOrAssumpDefNode)node).getBody();
                while (body instanceof SubstInNode || body instanceof APSubstInNode) {
                    write("wrapper", node.getUid(), span(body));
                    body = body instanceof SubstInNode copy ? copy.getBody() : ((APSubstInNode)body).getBody();
                }
            }
        }
    }

    private void reference(LevelNode owner, LevelNode target, String relation, String role, SemanticNode site)
            throws IOException {
        declare(target);
        String token = site instanceof OpApplNode app && role.equals("use") ? operatorSite(app) : "";
        write("ref", owner.getUid(), target.getUid(), relation, role, span(site), token);
    }

    private void structural(LevelNode owner, LevelNode target, String relation, SemanticNode site)
            throws IOException {
        declare(target);
        write("struct", owner.getUid(), target.getUid(), relation, span(site));
    }

    private void parameters(LevelNode owner, FormalParamNode[] params) throws IOException {
        if (params != null) {
            for (FormalParamNode param : params) {
                reference(owner, param, "reference", "declaration", param);
            }
        }
    }

    private void operator(OpDefNode op) throws IOException {
        if (op.getSource() != op || !visited.add(op.getUid())) return;
        parameters(op, op.getParams());
        expression(op, op.getBody(), "reference");
        write("body", op.getUid());
    }

    private void expression(LevelNode owner, SemanticNode node, String relation) throws IOException {
        if (node == null || !visited.add(node.getUid())) return;
        if (node instanceof OpApplNode app) {
            SymbolNode op = app.getOperator();
            TreeNode label = selectedTheorem(app);
            if (label != null) {
                declare(app.subExpressionOf);
                write("ref", owner.getUid(), app.subExpressionOf.getUid(), relation, "use",
                      span(app), span(label.getLocation()));
            } else {
                reference(owner, op, relation, "use", app);
            }
            if (op.getName().toString().equals("$Qed")) write("qed", owner.getUid(), op.getUid());
            parameters(owner, app.getUnbdedQuantSymbols());
            if (app.getBdedQuantSymbolLists() != null) {
                for (FormalParamNode[] group : app.getBdedQuantSymbolLists()) parameters(owner, group);
            }
        } else if (node instanceof OpArgNode arg) {
            reference(owner, arg.getOp(), relation, "use", arg);
        } else if (node instanceof AssumeProveNode goal) {
            for (SemanticNode assumption : goal.getAssumes()) {
                expression(owner, assumption, "theorem_assumption");
            }
            expression(owner, goal.getProve(), "theorem_conclusion");
            return;
        } else if (node instanceof LetInNode let) {
            for (OpDefNode op : let.getLets()) {
                reference(owner, op, "reference", "declaration", op);
                operator(op);
            }
            expression(owner, let.getBody(), relation);
            return;
        } else if (node instanceof NewSymbNode binder) {
            reference(owner, binder.getOpDeclNode(), "reference", "declaration", binder);
            expression(owner, binder.getSet(), relation);
            return;
        } else if (node instanceof SymbolNode symbol) {
            reference(owner, symbol, relation, "use", node);
            return;
        } else if (node instanceof InstanceNode instance) {
            instance(owner, instance);
            return;
        } else if (node instanceof SubstInNode copy) {
            expression(owner, copy.getBody(), relation);
            return;
        } else if (node instanceof APSubstInNode copy) {
            expression(owner, copy.getBody(), relation);
            return;
        } else if (node instanceof NumeralNode number && relation.equals("instance_value")) {
            write("literal", number.useVal() ? number.val() : number.bigVal());
        }
        SemanticNode[] children = node.getChildren();
        if (children != null) {
            for (SemanticNode child : children) expression(owner, child, relation);
        }
    }

    private void instance(LevelNode owner, InstanceNode instance) throws IOException {
        write("instance", owner.getUid(), instance.getName() == null ? "" : instance.getName(),
              instance.getModule().getName(), span(instance));
        for (Subst subst : instance.substs) {
            declare(subst.getOp());
            write("subst", subst.getOp().getUid(), span(subst.getExpr()), subst.isImplicit());
            expression(owner, subst.getExpr(), "instance_value");
        }
    }

    private void theorem(TheoremNode theorem) throws IOException {
        if (!visited.add(theorem.getUid())) return;
        declare(theorem);
        ThmOrAssumpDefNode def = theorem.getDef();
        if (def != null) {
            structural(theorem, def, "theorem_definition", theorem);
            parameters(def, def.getParams());
        }
        expression(def == null ? theorem : def, theorem.getTheorem(), "reference");
        if (theorem.getProof() instanceof LeafProofNode leaf) {
            if (leaf.getOnlyFlag()) write("only", theorem.getUid());
            for (LevelNode fact : leaf.getFacts()) expression(theorem, fact, "proof_fact");
            definitions(theorem, leaf, leaf.getDefs(), "use");
        } else if (theorem.getProof() instanceof NonLeafProofNode proof) {
            for (LevelNode step : proof.getSteps()) {
                if (step instanceof TheoremNode child) {
                    reference(theorem, child, "proof_step_order", "use", child);
                    theorem(child);
                } else if (step instanceof InstanceNode instance) {
                    instance(theorem, instance);
                } else if (step instanceof UseOrHideNode use) {
                    for (LevelNode fact : use.facts) expression(theorem, fact, "proof_fact");
                    definitions(theorem, use, use.defs, "directive");
                } else {
                    expression(theorem, step, "reference");
                }
            }
        }
        write("body", theorem.getUid());
    }

    private void definitions(TheoremNode owner, SemanticNode clause, SymbolNode[] targets, String role)
            throws IOException {
        if (targets.length == 0) return;
        TreeNode syntax = clause.getTreeNode();
        TreeNode[] children = syntax == null ? null : syntax.heirs();
        if (children != null && children.length == 2 && "N_ProofStep".equals(syntax.getImage())) {
            children = children[1].heirs();
        }
        int start = -1;
        if (children != null) {
            for (int i = 0; i < children.length; i++) {
                if ("DEF".equals(children[i].getImage())) start = i + 1;
            }
        }
        boolean aligned = start >= 0 && children.length - start == targets.length * 2 - 1;
        for (int i = 0; aligned && i < targets.length; i++) {
            aligned = "N_GeneralId".equals(children[start + 2 * i].getImage())
                    && (i == 0 || ",".equals(children[start + 2 * i - 1].getImage()));
        }
        for (int i = 0; i < targets.length; i++) {
            declare(targets[i]);
            String token = aligned ? span(children[start + 2 * i].getLocation()) : "";
            write("ref", owner.getUid(), targets[i].getUid(), "proof_def", role, span(clause), token);
        }
    }

    private void module(ModuleNode module) throws IOException {
        if (!visited.add(module.getUid())) return;
        declare(module);
        for (ModuleNode inner : module.getInnerModules()) module(inner);
        for (OpDeclNode decl : module.getConstantDecls()) export(module, decl);
        for (OpDeclNode decl : module.getVariableDecls()) export(module, decl);
        for (OpDefNode op : module.getOpDefs()) {
            if (op.getLocation().source().equals(module.getLocation().source())) {
                export(module, op);
                operator(op);
            }
        }
        for (ThmOrAssumpDefNode def : module.getThmOrAssDefs()) {
            if (def.getLocation().source().equals(module.getLocation().source())) export(module, def);
        }
        for (InstanceNode instance : module.getInstances()) {
            if (visited.add(instance.getUid())) instance(module, instance);
        }
        for (AssumeNode assumption : module.getAssumptions()) {
            if (!visited.add(assumption.getUid())) continue;
            declare(assumption);
            ThmOrAssumpDefNode def = assumption.getDef();
            if (def != null) structural(assumption, def, "assumption_use", assumption);
            expression(assumption, assumption.getAssume(), "reference");
            write("body", assumption.getUid());
        }
        for (TheoremNode theorem : module.getTheorems()) theorem(theorem);
        write("body", module.getUid());
    }

    private void export(ModuleNode module, SymbolNode symbol) throws IOException {
        if (!symbol.isLocal()) structural(module, symbol, "module_export", symbol);
        else declare(symbol);
    }

    public static void main(String[] args) throws Exception {
        String source = args[0];
        SpecObj spec = new SpecObj(source, new SimpleFilenameToStream());
        long start = System.nanoTime();
        int status = SANY.frontEndMain(spec, source, System.err);
        long resolved = System.nanoTime();
        if (status != 0 || spec.getErrorLevel() != 0 || spec.getRootModule() == null) {
            System.err.println(spec.getParseErrors());
            System.err.println(spec.getSemanticErrors());
            System.exit(1);
        }
        try (BufferedWriter output = Files.newBufferedWriter(Path.of(args[1]), StandardCharsets.UTF_8)) {
            SanyGraph graph = new SanyGraph(output);
            graph.write("sany-graph-4", spec.getRootModule().getName());
            for (String warning : spec.getSemanticErrors().getWarnings()) {
                graph.write("warning", Base64.getEncoder().encodeToString(warning.getBytes(StandardCharsets.UTF_8)));
            }
            for (ModuleNode module : spec.getExternalModuleTable().getModuleNodes()) graph.module(module);
            graph.write("end", graph.records);
        }
        if (args.length == 3) {
            Files.writeString(Path.of(args[2]), (resolved - start) + " " + (System.nanoTime() - resolved));
        }
    }
}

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
import tla2sany.drivers.SANY;
import tla2sany.modanalyzer.SpecObj;
import tla2sany.st.Location;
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
        Location location = node.getLocation();
        int[] c = location.getCoordinates();
        if (c[0] <= 0) return "";
        return location.source() + ":" + c[0] + ":" + c[1] + ":" + c[2] + ":" + c[3];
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
    }

    private void reference(LevelNode owner, LevelNode target, String relation, String role, SemanticNode site)
            throws IOException {
        declare(target);
        write("ref", owner.getUid(), target.getUid(), relation, role, span(site));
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
    }

    private void expression(LevelNode owner, SemanticNode node, String relation) throws IOException {
        if (node == null || !visited.add(node.getUid())) return;
        if (node instanceof OpApplNode app) {
            SymbolNode op = app.getOperator();
            reference(owner, op, relation, "use", app);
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
            reference(theorem, def, "theorem_definition", "use", theorem);
            parameters(def, def.getParams());
        }
        expression(def == null ? theorem : def, theorem.getTheorem(), "reference");
        if (theorem.getProof() instanceof LeafProofNode leaf) {
            if (leaf.getOnlyFlag()) write("only", theorem.getUid());
            for (LevelNode fact : leaf.getFacts()) expression(theorem, fact, "proof_fact");
            for (SymbolNode target : leaf.getDefs()) reference(theorem, target, "proof_def", "use", leaf);
        } else if (theorem.getProof() instanceof NonLeafProofNode proof) {
            for (LevelNode step : proof.getSteps()) {
                if (step instanceof TheoremNode child) {
                    reference(theorem, child, "proof_step_order", "use", child);
                    theorem(child);
                } else if (step instanceof InstanceNode instance) {
                    instance(theorem, instance);
                } else if (step instanceof UseOrHideNode use) {
                    for (LevelNode fact : use.facts) expression(theorem, fact, "proof_fact");
                    for (SymbolNode target : use.defs) reference(theorem, target, "proof_def", "use", use);
                } else {
                    expression(theorem, step, "reference");
                }
            }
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
            if (def != null) reference(assumption, def, "assumption_use", "use", assumption);
            expression(assumption, assumption.getAssume(), "reference");
        }
        for (TheoremNode theorem : module.getTheorems()) theorem(theorem);
    }

    private void export(ModuleNode module, SymbolNode symbol) throws IOException {
        if (!symbol.isLocal()) reference(module, symbol, "module_export", "use", symbol);
        else declare(symbol);
    }

    public static void main(String[] args) throws Exception {
        String source = args[0];
        SpecObj spec = new SpecObj(source, new SimpleFilenameToStream());
        int status = SANY.frontEndMain(spec, source, System.err);
        if (status != 0 || spec.getErrorLevel() != 0 || spec.getRootModule() == null) {
            System.err.println(spec.getParseErrors());
            System.err.println(spec.getSemanticErrors());
            System.exit(1);
        }
        try (BufferedWriter output = Files.newBufferedWriter(Path.of(args[1]), StandardCharsets.UTF_8)) {
            SanyGraph graph = new SanyGraph(output);
            graph.write("sany-graph-1", spec.getRootModule().getName());
            for (String warning : spec.getSemanticErrors().getWarnings()) {
                graph.write("warning", Base64.getEncoder().encodeToString(warning.getBytes(StandardCharsets.UTF_8)));
            }
            for (ModuleNode module : spec.getExternalModuleTable().getModuleNodes()) graph.module(module);
            graph.write("end", graph.records);
        }
    }
}

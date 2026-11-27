"""RETRY-SLICE-WHOLE-OWNER-001: a retry shows a grounded target WHOLE when its complete source fits, as attempt 1 does.

MEASURED (live CLI run 2, 20261127T152011-6e966c75, Petclinic): every retry's EXISTING OWNER block was the member slice
`VetRestControllerV1.listVets, lines 58-81 ... tier=member_exact` - no imports, no class header (`implements VetsApi`), no
leading `@Override` - although the file is under 6.5k characters. The model said so ("The provided context doesn't show the
full class annotations") and kept the missing-@Override candidate for three attempts. TRACED: attempt 1 builds the known-target
package with whole_when_fits=True (DEVELOPER-CONTEXT-AUTHORITY-001); repair_orchestrator._prepare_retry_context built the
retry's member-hint package without it, so every retry of a grounded target fell back to member-only rendering.
Release relevance (2026-11-28): both release tasks' bounded repair re-opens a grounded target (modular-app
UserServiceImpl.saveUser; maven-resolver B1 callers), where an import or the class's fields are outside the member body.

Repository-independent: the modular-app owner's real shape, the real retry-context preparation, no model.
"""
from test_dev_inv_001_investigation import _minimal_attempt_ctx

from kriya.workflow.attempt import _prepare_retry_context
from kriya.workflow.failure import Failure, FileLocation
from kriya.workflow.state import GenerationState

PATH = "repository/src/main/java/com/narendra/app/serviceImpl/UserServiceImpl.java"
OWNER = """package com.narendra.app.serviceImpl;
import com.narendra.app.converter.UserRepositoryConverter;
import com.narendra.app.core.dto.User;
import com.narendra.app.core.ports.UserService;
import com.narendra.app.repository.UserRepository;
import lombok.AllArgsConstructor;
import java.util.Collection;
import java.util.stream.Collectors;

@AllArgsConstructor
public class UserServiceImpl implements  UserService {
    public UserRepository userRepository;
    public UserRepositoryConverter userRepositoryConverter;

    @Override
    public Collection<User> getAllUsers() {
        return userRepository
                .findAll()
                .stream()
                .map(userEntity -> userRepositoryConverter.mapToDto(userEntity))
                .collect(Collectors.toList());
    }

    @Override
    public void saveUser(User user) {
        if (user == null) {
            throw new IllegalArgumentException("user must not be null");
        }
        userRepository.save(userRepositoryConverter.mapToEntity(user));
    }

    @Override
    public Boolean doesUserExists(String name) {
        return !userRepository.findByName(name).isEmpty();
    }

}
"""
SAVE_LINE = OWNER.splitlines().index("    public void saveUser(User user) {") + 1
FILLER = "".join(f"    public int helper{i}(int a) {{\n        return a + {i};\n    }}\n\n" for i in range(400))


def _prepare(tmp_path, owner, prompt_window):
    (tmp_path / os_dirname(PATH)).mkdir(parents=True, exist_ok=True)
    (tmp_path / PATH).write_text(owner)
    ctx = _minimal_attempt_ctx(tmp_path, goal="Make UserServiceImpl.saveUser validate the user before saving it.\n",
                               retrieval_member_hints={}, architect_files=[PATH], expected_files_upfront=[PATH],
                               architect_basename_to_path={"UserServiceImpl.java": PATH})
    failure = Failure(type="final_authority", message="ORACLE FAIL [TESTS] the sealed oracle or an existing test fails",
                      raw_output="ORACLE FAIL [TESTS]", likely_files=[PATH],
                      file_locations=[FileLocation(filepath=PATH, line=SAVE_LINE)], attempt=1)
    state = GenerationState()
    state.attempt_number, state.last_attempt_mode, state.last_failure = 2, "targeted", failure
    state.budgets.last_failure_signature = (failure.type, failure.message[:40])
    events = []
    state.record_event = events.append  # type: ignore[method-assign]
    return _prepare_retry_context(state, ctx, target_files=[PATH], prompt_window=prompt_window, model_identity="m"), events


def os_dirname(path):
    return path.rsplit("/", 1)[0]


def test_a_grounded_target_that_fits_is_shown_whole_on_retry(tmp_path):
    prep, events = _prepare(tmp_path, OWNER, 16384)
    assert "saveUser" in "".join(prep.member_hints[PATH])                       # still grounded on the failing member
    rendered = prep.member_hint_rendered
    assert "public class UserServiceImpl implements  UserService {" in rendered   # the class header
    assert "import com.narendra.app.core.dto.User;" in rendered                    # the imports
    assert "    @Override\n    public void saveUser(User user) {" in rendered      # the member's leading annotation
    assert "public UserRepositoryConverter userRepositoryConverter;" in rendered   # the fields the body uses
    assert rendered.count("public void saveUser(User user) {") == 1                # shown once, never twice
    [package] = [e for e in events if e.kind == "context.retry_member_hint_package"]
    assert {(t["path"], t["tier"]) for t in package.details["tiers"]} >= {(PATH, "full")}


def test_a_target_too_large_to_show_whole_stays_member_scoped_on_retry(tmp_path):
    """Negative control: the upgrade only spends room that exists; a large owner keeps its exact member slice."""
    big = OWNER.replace("    @Override\n    public Boolean doesUserExists", FILLER + "    @Override\n    public Boolean doesUserExists")
    prep, events = _prepare(tmp_path, big, 8000)
    rendered = prep.member_hint_rendered
    assert "throw new IllegalArgumentException(\"user must not be null\");" in rendered
    assert "return a + 399;" not in rendered                                         # only signatures of the rest
    [package] = [e for e in events if e.kind == "context.retry_member_hint_package"]
    assert (PATH, "full") not in {(t["path"], t["tier"]) for t in package.details["tiers"]}

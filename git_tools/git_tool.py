import os
import subprocess
import datetime
import time
import hashlib
import re


# Configuration parameters
REPO_PATH = "/path/to/your/git/repo"
TARGET_DIR = "/path/to/target_dir"
LOG_DIR = "/path/to/log_dir"


def is_lfs_pointer(content):
    try:
        text = content.decode("utf-8", errors="ignore")
        return text.startswith("version https://git-lfs.github.com/spec/v1")
    except Exception:
        return False

def get_lfs_oid_from_pointer(content):
    try:
        text = content.decode("utf-8", errors="ignore")
        match = re.search(r'oid sha256:([0-9a-fA-F]{64})', text)
        if match:
            return match.group(1)
    except Exception:
        pass
    return None

def find_lfs_object(repo_path, oid):
    obj_path = os.path.join(repo_path, ".git", "lfs", "objects", oid[:2], oid[2:4], oid)
    if os.path.isfile(obj_path):
        return obj_path
    return None



def timestamp():
    return time.strftime("[%Y-%m-%d %H:%M:%S]", time.localtime())

def run_git_command(args, timeout=30):
    try:
        result = subprocess.run(
            ["git"] + args,
            cwd=REPO_PATH,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=True,
            timeout=timeout
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        print(f"{timestamp()} Git command execution failed: {' '.join(args)}\nError: {e.stderr}")
        return ""
    except subprocess.TimeoutExpired:
        print(f"{timestamp()} Git command timeout: {' '.join(args)}")
        return ""

def get_commits(n=10):
    log = run_git_command([
        "log", "--pretty=format:%H|%an|%ad|%s", "--date=iso", "-n", str(n)
    ])
    commits = []
    for line in log.splitlines():
        if line.count("|") == 3:
            commit_id, author, date, message = line.split("|", 3)
            commits.append({
                "commit_id": commit_id,
                "author": author,
                "date": date,
                "message": message
            })
    return commits

def get_commit_file_status(commit_id):
    result = run_git_command([
        "diff-tree", "--no-commit-id", "--name-status", "-r", "--root", commit_id
    ])
    files = []
    for line in result.splitlines():
        parts = line.split('\t')
        status = parts[0]
        if status.startswith('R') or status.startswith('C'):
            if len(parts) >= 3:
                path = parts[2]
            else:
                continue
        else:
            if len(parts) >= 2:
                path = parts[1]
            else:
                continue
        files.append({'path': path, 'status': status[0]})
    return files

def is_safe_path(base_path, target_path):
    base_path = os.path.realpath(base_path)
    target_path = os.path.realpath(target_path)
    try:
        return os.path.commonpath([base_path]) == os.path.commonpath([base_path, target_path])
    except ValueError:
        return False

def parse_number_range(input_str, max_num):
    input_str = input_str.replace("，", ",").replace(" ", "")
    result = set()
    for part in input_str.split(","):
        if "-" in part:
            try:
                start, end = part.split("-", 1)
                if start.isdigit() and end.isdigit():
                    s, e = int(start), int(end)
                    if 1 <= s <= e <= max_num:
                        result.update(range(s, e + 1))
            except Exception:
                continue
        elif part.isdigit():
            n = int(part)
            if 1 <= n <= max_num:
                result.add(n)
    return sorted(result)

def file_hash(content):
    h = hashlib.sha256()
    if isinstance(content, str):
        content = content.encode("utf-8")
    h.update(content)
    return h.hexdigest()

def file_hash_from_disk(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(8192)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None

def restore_files(commit_id, files_status, restore_base_dir, need_delete_list, conflict_records, restored_files_set):
    """
    Restore files from specified commit
    - If encountering files with same name, prioritize files restored from earlier commits (with smaller indices)
    """
    for file_info in files_status:
        file = file_info['path']
        status = file_info['status']
        if status == 'D':
            need_delete_list.append(file)
            print(f"{timestamp()} Need to delete: {file}")
            continue

        rel_file_path = os.path.normpath(file)
        target_path = os.path.normpath(os.path.join(restore_base_dir, rel_file_path))
        os.makedirs(os.path.dirname(target_path), exist_ok=True)

        # Check if file has already been restored (prioritize earlier commits)
        if rel_file_path in restored_files_set:
            print(f"{timestamp()} Conflict: {rel_file_path} already restored by earlier commit, skipping.")
            conflict_records.append({
                "file": rel_file_path,
                "reason": "Already restored by earlier commit, skipping subsequent restores"
            })
            continue

        if is_safe_path(restore_base_dir, target_path):
            try:
                result = subprocess.run(
                    ["git", "show", f"{commit_id}:{file}"],
                    cwd=REPO_PATH,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=True,
                    timeout=30
                )
                file_content = result.stdout if isinstance(result.stdout, bytes) else result.stdout.encode('utf-8')

                # Check if LFS pointer file
                if is_lfs_pointer(file_content):
                    oid = get_lfs_oid_from_pointer(file_content)
                    if oid:
                        lfs_obj_path = find_lfs_object(REPO_PATH, oid)
                        if lfs_obj_path:
                            with open(lfs_obj_path, "rb") as lf, open(target_path, "wb") as tf:
                                tf.write(lf.read())
                            print(f"{timestamp()} Restored LFS object content: {rel_file_path}")
                        else:
                            print(f"{timestamp()} LFS object not found: {rel_file_path}, restoring pointer file only")
                            with open(target_path, "wb") as f:
                                f.write(file_content)
                    else:
                        print(f"{timestamp()} Failed to parse LFS pointer OID, restoring pointer file only: {rel_file_path}")
                        with open(target_path, "wb") as f:
                            f.write(file_content)
                else:
                    with open(target_path, "wb") as f:
                        f.write(file_content)
                print(f"{timestamp()} Restored: {rel_file_path}")
                restored_files_set.add(rel_file_path)
            except subprocess.CalledProcessError as e:
                print(f"{timestamp()} Failed to restore file: {file}, Git error: {e.stderr}")
            except subprocess.TimeoutExpired:
                print(f"{timestamp()} File restore timeout: {file}")
            except Exception as e:
                print(f"{timestamp()} Failed to restore file: {file}, reason: {e}")
        else:
            print(f"{timestamp()} Warning: Unsafe file path, skipped: {file}")



def write_log(commit, files):
    date_str = datetime.datetime.now().strftime("%Y%m%d")
    log_path = os.path.join(LOG_DIR, f"log_{date_str}.txt")
    os.makedirs(LOG_DIR, exist_ok=True)
    try:
        with open(log_path, "a", encoding="utf-8") as logf:
            logf.write("="*40 + "\n")
            logf.write(f"Time: {datetime.datetime.now()}\n")
            logf.write(f"Commit ID: {commit['commit_id']}\n")
            logf.write(f"Author: {commit['author']}\n")
            logf.write(f"Commit Date: {commit['date']}\n")
            logf.write(f"Message: {commit['message']}\n")
            logf.write("Files involved:\n")
            for file in files:
                logf.write(f"   {file}\n")
    except Exception as e:
        print(f"{timestamp()} Log write failed: {e}")

def write_conflict_log(conflict_records):
    if not conflict_records:
        return
    date_str = datetime.datetime.now().strftime("%Y%m%d")
    log_path = os.path.join(LOG_DIR, f"{date_str}_conflict.txt")
    os.makedirs(LOG_DIR, exist_ok=True)
    try:
        with open(log_path, "a", encoding="utf-8") as logf:
            logf.write("="*20 + f" {datetime.datetime.now()} " + "="*20 + "\n")
            logf.write("The following files had content conflicts during restoration (earlier commit retained):\n")
            for rec in conflict_records:
                logf.write(f"File: {rec['file']}\n")
                logf.write(f"  Reason: {rec['reason']}\n\n")
        print(f"{timestamp()} Conflict log written to: {log_path}")
    except Exception as e:
        print(f"{timestamp()} Conflict log write failed: {e}")

def write_need_to_delete_log(delete_list):
    if not delete_list:
        return
    date_str = datetime.datetime.now().strftime("%Y%m%d")
    log_path = os.path.join(LOG_DIR, f"{date_str}_Need_To_Delete.txt")
    os.makedirs(LOG_DIR, exist_ok=True)
    try:
        with open(log_path, "a", encoding="utf-8") as logf:
            logf.write("="*20 + f" {datetime.datetime.now()} " + "="*20 + "\n")
            logf.write("The following files need manual deletion (recorded only, not auto-deleted):\n")
            for file in delete_list:
                logf.write(f"{file}\n")
        print(f"{timestamp()} Delete list written to: {log_path}, please manually delete the above files.")
    except Exception as e:
        print(f"{timestamp()} Delete list write failed: {e}")

def select_files(files):
    if not files:
        print(f"{timestamp()} This commit contains no files.")
        return []
    print("Files involved:")
    for i, f in enumerate(files, 1):
        print(f"{i}. {f}")
    try:
        chosen = input("Enter file numbers to restore (supports commas and ranges, e.g., 1-3,5, empty for all): ").strip()
    except (EOFError, KeyboardInterrupt):
        print(f"\n{timestamp()} Input interrupted, exiting.")
        return []
    if not chosen:
        return files
    try:
        num_list = parse_number_range(chosen, max_num=len(files))
        selected = [files[i - 1] for i in num_list]
        if not selected:
            print(f"{timestamp()} No valid numbers selected, will restore all files.")
            return files
        return selected
    except Exception:
        print(f"{timestamp()} Invalid input format, will restore all files.")
        return files

def check_directories():
    for d in [REPO_PATH, TARGET_DIR, LOG_DIR]:
        if not os.path.isdir(d):
            print(f"{timestamp()} Directory does not exist: {d}")
            return False
    return True

def grant_all_permission(path):
    """
    Recursively set directory and all files to 777 permissions (read/write/execute for all)
    """
    for root, dirs, files in os.walk(path):
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), 0o777)
            except Exception as e:
                print(f"{timestamp()} Failed to change directory permissions: {os.path.join(root, d)}, reason: {e}")
        for f in files:
            try:
                os.chmod(os.path.join(root, f), 0o777)
            except Exception as e:
                print(f"{timestamp()} Failed to change file permissions: {os.path.join(root, f)}, reason: {e}")
    try:
        os.chmod(path, 0o777)
    except Exception as e:
        print(f"{timestamp()} Failed to change top directory permissions: {path}, reason: {e}")

def main():
    if not check_directories():
        return

    commits = get_commits()
    if not commits:
        print(f"{timestamp()} No valid Git commits found.")
        return

    date_str = datetime.datetime.now().strftime("%Y%m%d")
    restore_base_dir = os.path.join(TARGET_DIR, date_str)
    os.makedirs(restore_base_dir, exist_ok=True)

    print("Recent Git commits:")
    for idx, commit in enumerate(commits, 1):
        short_id = commit['commit_id'][:8]
        print(f"{idx}. {short_id} | {commit['author']} | {commit['date']} | {commit['message']}")

    try:
        chosen = input("Enter commit numbers to restore (supports commas and ranges, e.g., 1-3,5): ").strip()
    except (EOFError, KeyboardInterrupt):
        print(f"\n{timestamp()} Input interrupted, exiting.")
        return
    if not chosen:
        print(f"{timestamp()} No input, exited.")
        return
    try:
        num_list = parse_number_range(chosen, max_num=len(commits))
        if not num_list:
            print(f"{timestamp()} No valid numbers, exited.")
            return
    except Exception:
        print(f"{timestamp()} Invalid input format. Please enter numbers separated by commas or ranges.")
        return

    need_delete_list = []
    conflict_records = []
    restored_files_set = set()  # Track already restored file paths

    for idx in num_list:
        commit = commits[idx - 1]
        print(f"\n{timestamp()} Processing commit {idx}: {commit['commit_id']} - {commit['message']}")
        files_status = get_commit_file_status(commit["commit_id"])
        if not files_status:
            print(f"{timestamp()} This commit has no files to restore.")
            continue
        files_to_restore = select_files([f['path'] for f in files_status])
        if not files_to_restore:
            print(f"{timestamp()} No files selected, skipping this commit.")
            continue
        filtered_files_status = [fs for fs in files_status if fs['path'] in files_to_restore]
        restore_files(
            commit["commit_id"],
            filtered_files_status,
            restore_base_dir,
            need_delete_list,
            conflict_records,
            restored_files_set  # Pass the restored set
        )
        write_log(commit, [f['path'] for f in filtered_files_status if f['status'] != 'D'])
        print(f"{timestamp()} File restoration for this commit completed.")

    write_conflict_log(conflict_records)
    write_need_to_delete_log(need_delete_list)

    print(f"\n{timestamp()} All operations completed, files restored to: {restore_base_dir}, logs generated.")

    print(f"{timestamp()} Recursively granting all permissions (read/write/execute) to {restore_base_dir} and subfiles...")
    grant_all_permission(restore_base_dir)
    print(f"{timestamp()} Permissions granted.")


if __name__ == "__main__":
    main()
"""
Runpod | CLI | Pod | Commands
"""

import os
import shlex
import tempfile
import uuid

import click
from prettytable import PrettyTable

from runpod import create_pod, get_pods

from ...utils import ssh_cmd


@click.group("pod", help="Manage and interact with pods.")
def pod_cli():
    """A collection of CLI functions for Pod."""


@pod_cli.command("list")
def list_pods():
    """
    Lists the pods for the current user.
    """
    table = PrettyTable(["ID", "Name", "Status", "Image"])
    for pod in get_pods():
        table.add_row((pod["id"], pod["name"], pod["status"], pod["image"]))

    click.echo(table)


@pod_cli.command("create")
@click.argument("name", required=False)
@click.option("--image", default=None, help="The image to use for the pod.")
@click.option("--gpu-type", default=None, help="The GPU type to use for the pod.")
@click.option("--gpu-count", default=1, help="The number of GPUs to use for the pod.")
@click.option(
    "--support-public-ip",
    default=False,
    help="Require a public-IP-capable host (unsupported by REST API v2).",
)
def create_new_pod(
    name, image, gpu_type, gpu_count, support_public_ip
):  # pylint: disable=too-many-arguments
    """
    Creates a pod.
    """
    kwargs = {
        "gpu_count": gpu_count,
        "support_public_ip": support_public_ip,
    }

    if not name:
        name = click.prompt("Enter pod name", default="RunPod-CLI-Pod")

    quick_launch = click.confirm("Would you like to launch default pod?", abort=True)
    if quick_launch:
        image = "runpod/base:0.0.0"
        gpu_type = "NVIDIA GeForce RTX 3090"
        kwargs["ports"] = "22/tcp"

        click.echo("Launching default pod...")

    new_pod = create_pod(name, image, gpu_type, **kwargs)

    click.echo(f'Pod {new_pod["id"]} has been created.')


@pod_cli.command("connect")
@click.argument("pod_id")
def connect_to_pod(pod_id):
    """
    Open an interactive terminal on a pod over SSH.

    Requires an SSH key on your account (rp ssh add).
    """
    click.echo(f"Connecting to pod {pod_id}...")
    try:
        ssh = ssh_cmd.SSHConnection(pod_id)
    except (ValueError, TimeoutError) as exc:
        raise click.ClickException(str(exc)) from exc
    ssh.launch_terminal()


@pod_cli.command("sync")
@click.argument("source_pod_id")
@click.argument("dest_pod_id")
@click.argument("source_workspace", default="/workspace")
@click.argument("dest_workspace", default="/workspace")
def sync_pods(source_pod_id, dest_pod_id, source_workspace, dest_workspace):
    """
    Sync data between two pods via SSH.
    
    Transfers files from source_pod_id:source_workspace to dest_pod_id:dest_workspace.
    The workspace will be zipped and transferred to avoid file name conflicts.
    
    📋 PREREQUISITES:
    
    1. SSH Key Setup:
       • You must have an SSH key configured in your Runpod account
       • If you don't have one, create it with: rp ssh add
       • List your keys with: rp ssh list
    
    2. Pod Configuration:
       • Both pods must have SSH access enabled
       • For running pods using official Runpod templates, you may need to add
         your public key to the PUBLIC_KEY environment variable and restart the pod
    
    ⚠️  IMPORTANT NOTES:
    
    • If a pod was started before adding your SSH key, you'll need to:
      1. Stop the pod
      2. Add PUBLIC_KEY environment variable with your public key
      3. Restart the pod
    
    • The sync creates a unique folder (sync_XXXXXXXX) in the destination to avoid
      file conflicts
    
    📖 EXAMPLES:
    
    Basic sync (uses /workspace as default):
        runpod pod sync pod1 pod2
    
    Custom paths:
        runpod pod sync pod1 pod2 /workspace/data /workspace/backup
    
    Different directories:
        runpod pod sync pod1 pod2 /home/user/files /workspace/imported
    """
    
    # Check if user has SSH keys configured
    try:
        from ...groups.ssh.functions import get_user_pub_keys
        user_keys = get_user_pub_keys()
        if not user_keys:
            click.echo("❌ No SSH keys found in your Runpod account!")
            click.echo("")
            click.echo("🔑 To create an SSH key, run:")
            click.echo("   rp ssh add")
            click.echo("")
            click.echo("📖 For more help, see:")
            click.echo("   rp ssh add --help")
            return
        else:
            click.echo(f"✅ Found {len(user_keys)} SSH key(s) in your account")
    except Exception as e:
        click.echo(f"⚠️  Warning: Could not verify SSH keys: {str(e)}")
        click.echo("Continuing with sync attempt...")
    
    click.echo(f"🔄 Syncing from {source_pod_id}:{source_workspace} to {dest_pod_id}:{dest_workspace}")
    
    # Generate unique folder name to avoid conflicts
    transfer_id = str(uuid.uuid4())[:8]
    temp_zip_name = f"sync_{transfer_id}.tar.gz"
    dest_folder = f"sync_{transfer_id}"
    
    try:
        # Connect to source pod
        click.echo(f"📡 Connecting to source pod {source_pod_id}...")
        with ssh_cmd.SSHConnection(source_pod_id) as source_ssh:
            
            # Count files in source directory
            click.echo(f"📊 Counting files in {source_workspace}...")
            _, stdout, _ = source_ssh.ssh.exec_command(f"find {shlex.quote(source_workspace)} -type f | wc -l")
            file_count = stdout.read().decode().strip()
            click.echo(f"📁 Found {file_count} files in source workspace")
            
            # Check if source directory exists
            _, stdout, stderr = source_ssh.ssh.exec_command(f"test -d {shlex.quote(source_workspace)} && echo 'exists' || echo 'not_found'")
            result = stdout.read().decode().strip()
            if result != 'exists':
                click.echo(f"❌ Error: Source workspace {source_workspace} does not exist on pod {source_pod_id}")
                return
            
            # Create tar.gz archive of the workspace
            click.echo(f"📦 Creating archive of {source_workspace}...")
            archive_path = f"/tmp/{temp_zip_name}"
            # "." covers a bare relative name; "--" keeps a name such as
            # "-data" from being read as a tar option.
            source_parent = os.path.dirname(source_workspace) or "."
            tar_command = f"cd {shlex.quote(source_parent)} && tar -czf {shlex.quote(archive_path)} -- {shlex.quote(os.path.basename(source_workspace))}"
            source_ssh.run_commands([tar_command])
            
            # Check if archive was created successfully
            _, stdout, _ = source_ssh.ssh.exec_command(f"test -f {shlex.quote(archive_path)} && echo 'created' || echo 'failed'")
            archive_result = stdout.read().decode().strip()
            if archive_result != 'created':
                click.echo("❌ Error: Failed to create archive on source pod")
                return
            
            # Get archive size for progress indication
            _, stdout, _ = source_ssh.ssh.exec_command(f"du -h {shlex.quote(archive_path)} | cut -f1")
            archive_size = stdout.read().decode().strip()
            click.echo(f"✅ Archive created successfully ({archive_size})")
            
            # Download archive to local temp file
            click.echo("⬇️  Downloading archive to local machine...")
            with tempfile.NamedTemporaryFile(delete=False, suffix=".tar.gz") as temp_file:
                local_temp_path = temp_file.name
                source_ssh.get_file(archive_path, local_temp_path)
            
            # Clean up archive on source pod
            source_ssh.run_commands([f"rm -f {shlex.quote(archive_path)}"])
        
        # Connect to destination pod
        click.echo(f"📡 Connecting to destination pod {dest_pod_id}...")
        with ssh_cmd.SSHConnection(dest_pod_id) as dest_ssh:
            
            # Check if destination directory exists, create if not
            click.echo(f"📂 Preparing destination workspace {dest_workspace}...")
            dest_ssh.run_commands([f"mkdir -p {shlex.quote(dest_workspace)}"])
            
            # Upload archive to destination pod
            click.echo("⬆️  Uploading archive to destination pod...")
            dest_archive_path = f"/tmp/{temp_zip_name}"
            dest_ssh.put_file(local_temp_path, dest_archive_path)
            
            # Extract archive in destination workspace
            click.echo(f"📦 Extracting archive to {dest_workspace}/{dest_folder}...")
            extract_command = f"cd {shlex.quote(dest_workspace)} && mkdir -p {shlex.quote(dest_folder)} && cd {shlex.quote(dest_folder)} && tar -xzf {shlex.quote(dest_archive_path)} --strip-components=1"
            dest_ssh.run_commands([extract_command])
            
            # Verify extraction and count files
            _, stdout, _ = dest_ssh.ssh.exec_command(f"find {shlex.quote(f'{dest_workspace}/{dest_folder}')} -type f | wc -l")
            dest_file_count = stdout.read().decode().strip()
            click.echo(f"📁 Extracted {dest_file_count} files to destination")
            
            # Clean up archive on destination pod
            dest_ssh.run_commands([f"rm -f {shlex.quote(dest_archive_path)}"])
            
            # Show final destination path
            click.echo("")
            click.echo("🎉 Sync completed successfully!")
            click.echo(f"📊 Files transferred: {file_count}")
            click.echo(f"📍 Destination location: {dest_pod_id}:{dest_workspace}/{dest_folder}")
            click.echo("")
            click.echo("💡 To access the synced files:")
            click.echo(f"   runpod ssh {dest_pod_id}")
            click.echo(f"   cd {dest_workspace}/{dest_folder}")
    
    except Exception as e:
        click.echo(f"❌ Error during sync: {str(e)}")
        click.echo("")
        click.echo("🔧 Troubleshooting tips:")
        click.echo("• Ensure both pods have SSH access enabled")
        click.echo("• Check that your SSH key is added to your Runpod account: rp ssh list")
        click.echo("• For running pods, you may need to add PUBLIC_KEY env var and restart")
        click.echo("• Verify the source and destination paths exist")
    finally:
        # Clean up local temp file
        try:
            if 'local_temp_path' in locals():
                os.unlink(local_temp_path)
        except OSError:
            # Best-effort cleanup of temp file
            pass

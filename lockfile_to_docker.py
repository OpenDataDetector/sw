#!/usr/bin/env python3

# /// script
# requires-python = ">= 3.10"
# dependencies = [
#   "rich",
#   "typer",
#   "jinja2",
#   "pydantic"
# ]
# ///


from pathlib import Path
import typer
from rich.console import Console
from rich.syntax import Syntax
from rich.panel import Panel
import json
from jinja2 import Template
from typing import Annotated, Any
import subprocess
from pydantic import BaseModel

DOCKERFILE_TEMPLATE = r"""

# Build the final image using base image

{% if flatten %}
# Grouped downloads of dependencies by root spec
{% for block in spec_blocks %}
{% set root = block[-1] -%}
# for {{ root.name }}-{{ root.hash }}
FROM {{ base_image }} AS stage-{{ root.name }}-{{ root.hash }}
{%- for spec in block %}
COPY --from={{ spec.full_url(oci_url) }} /spack /spack
{%- endfor %}
{% endfor %}

# Assemble stages into final image
FROM {{ base_image }}
{% for block in spec_blocks %}
{% set root = block[-1] -%}
COPY --from=stage-{{ root.name }}-{{ root.hash }} /spack /spack
{%- endfor %}

{% else %}

FROM {{ base_image }}
{% for block in spec_blocks %}
{% set root = block[-1] -%}
COPY --from={{ root.full_url(oci_url) }} /spack /spack
{%- endfor %}

{% endif %}



RUN <<EOT bash
set -eux
{{ preparation_script }}
EOT

RUN curl -LsSf https://astral.sh/uv/0.9.10/install.sh | sh
ENV PATH=/root/.local/bin:$PATH

COPY docker/download_geant4_datasets.sh /usr/local/bin
COPY docker/download_geant4_datasets.py /usr/local/bin/_download_geant4_datasets.py

ENV CCACHE_DIR=/ccache
RUN mkdir /ccache

RUN <<EOT bash
set -eux
set -o pipefail

base_dir=$(dirname $(find /spack -type d -name "root-*"))

echo "BASE_DIR=\$base_dir" >> ~/.bashrc

{% set geant4 = specs["geant4"] -%}
{% set geant4_dir = "\\$base_dir/"+geant4.name+"-"+geant4.version+"-"+geant4.hash+"/share/Geant4/data" -%}
mkdir /g4data
ln -sf /g4data {{ geant4_dir }}

EOT

RUN cat <<EOF >> ~/.bashrc

declare -a prefixes=(
{%- for _, spec in specs.items()|reverse -%}
{%- if (loop.index-1) % 3 == 0 %}
 {% endif %} {{ spec.name }}-{{ spec.version }}-{{ spec.hash }}
{%- endfor %}
)

# Configure \$CMAKE_PREFIX_PATH
for p in "\${prefixes[@]}"; do
    CMAKE_PREFIX_PATH="\$BASE_DIR/\$p\${CMAKE_PREFIX_PATH:+:\${CMAKE_PREFIX_PATH}}"
done
export CMAKE_PREFIX_PATH

# CLHEP has a special location
{% set clhep = specs["clhep"] -%}
export CMAKE_PREFIX_PATH=\$BASE_DIR/{{ clhep.name }}-{{ clhep.version }}-{{ clhep.hash }}/lib/CLHEP-{{ clhep.version }}:\$CMAKE_PREFIX_PATH

# Configure \$PATH Variable
for p in "\${prefixes[@]}"; do
    PATH="\$BASE_DIR/\$p/bin\${PATH:+:\${PATH}}"
done
export PATH

cat /etc/motd

EOF

{% set python_spec = specs["python"] -%}
# pyedm4hep + postprocessing packages into spack's Python, exact versions from
# docker/python_requirements.txt.
RUN --mount=type=bind,source=docker/python_requirements.txt,target=/tmp/python_requirements.txt <<PYINST bash
set -eux
base_dir=$(dirname $(find /spack -type d -name "root-*"))
uv pip install \
    --python "\$base_dir/{{ python_spec.name }}-{{ python_spec.version }}-{{ python_spec.hash }}/bin/python3" \
    --break-system-packages \
    -r /tmp/python_requirements.txt
PYINST

# Build ODD v6.0.2 (ACTS +odd variant conflicts with @main at @44.2.0:).
# v6.0.2 is the latest ODD tag and is geometry-identical to v5.0.0 — the tag the
# released ColliderML dataset was generated with — verified by calo geometry
# (ECal/HCal inner radii 316.8 / 362.5 mm + cell pitch) and tracker barrel layer
# radii, so it reproduces the dataset while staying on the current release. ODD
# ships its material map + b-field via Git LFS, so we `git lfs pull` after
# cloning (git-lfs is in the spack env on PATH here).
RUN <<EOT bash
set -eux
base_dir=$(dirname $(find /spack -type d -name "root-*"))

for dir in \$base_dir/*/; do
    [ -d "\$dir" ] || continue
    CMAKE_PREFIX_PATH="\${dir%/}\${CMAKE_PREFIX_PATH:+:\${CMAKE_PREFIX_PATH}}"
    [ -d "\${dir}lib" ] && LD_LIBRARY_PATH="\${dir}lib\${LD_LIBRARY_PATH:+:\${LD_LIBRARY_PATH}}"
done
export CMAKE_PREFIX_PATH LD_LIBRARY_PATH

git clone --depth 1 --branch v6.0.2 \
    https://gitlab.cern.ch/acts/OpenDataDetector.git /opt/odd
( cd /opt/odd && git lfs install --local && git lfs pull )
mkdir /tmp/odd-build && cd /tmp/odd-build
cmake /opt/odd -DCMAKE_INSTALL_PREFIX=/opt/odd-install
make -j$(nproc) && make install
rm -rf /tmp/odd-build

echo 'export ODD_PATH=/opt/odd' >> ~/.bashrc
echo 'export LD_LIBRARY_PATH=/opt/odd-install/lib:\${LD_LIBRARY_PATH}' >> ~/.bashrc

EOT

RUN cat <<EOF >> /etc/motd
==================== ColliderML Software Environment ===================
Download Geant4 datasets: 
$ download_geant4_datasets.sh
========================================================================
EOF

ENTRYPOINT ["/bin/bash"]

""".strip()

app = typer.Typer()
console = Console()


def manifest_exists(url: str):
    proc = subprocess.run(["docker", "manifest", "inspect", url], capture_output=True)
    return proc.returncode == 0


class Spec(BaseModel):
    name: str
    version: str
    hash: str

    class Dependency(BaseModel):
        name: str
        hash: str

        class Parameters(BaseModel):
            deptypes: list[str]

        parameters: Parameters

        @property
        def is_build_only(self) -> bool:
            return self.parameters.deptypes == ["build"]

    dependencies: list[Dependency] | None = None

    class External(BaseModel):
        path: str

    external: External | None = None

    @property
    def is_external(self) -> bool:
        return self.external is not None

    @property
    def full_name(self) -> str:
        return f"{self.name}-{self.version}-{self.hash}"

    def full_url(self, oci_url: str) -> str:
        # Replace = with _ for OCI URL compatibility
        tag = self.full_name.replace("=", "_")
        return f"{oci_url}:{tag}.spack"

    @property
    def markup(self) -> str:
        return f"{self.hash[:7]} [bold]{self.name}[cyan]@{self.version}[/cyan][/bold]"

    @property
    def unformatted(self) -> str:
        return f"{self.hash[:7]} {self.name}@{self.version}"

    def oci_url_markup(self, oci_url: str):
        return (
            f"{' '*4} ~> [italic]{oci_url}:[/italic][bold]{self.name}[/bold]-[cyan]{self.version}[/cyan]-[bold]{self.hash}[/bold][italic].spack[/italic]",
        )

    # @staticmethod
    # def from_dict(info: dict[str, Any]) -> "Spec":
    #     return Spec(name=info["name"], version=info["version"], hash=info["hash"])


@app.command()
def main(
    lockfile_path: Annotated[
        Path,
        typer.Argument(
            help="Path to the lockfile",
            exists=True,
            dir_okay=False,
            file_okay=True,
        ),
    ],
    base_image: Annotated[
        str,
        typer.Option(
            help="Base image to use. If not provided, will use the last layer as base image"
        ),
    ],
    output: Annotated[
        Path | None,
        typer.Option("-o", "--output", help="Output Dockerfile to this path"),
    ] = None,
    oci_url: Annotated[
        str,
        typer.Option(
            help="OCI URL to use. If not provided, will use the default OCI URL"
        ),
    ] = "ghcr.io/acts-project/spack-buildcache",
    verbose: bool = False,
    flatten: bool = False,
):
    if not lockfile_path.exists():
        print(f"Lockfile {lockfile_path} does not exist")
        typer.Exit(1)

    with lockfile_path.open("r") as f:
        lockfile = json.load(f)

    layers: list[Spec] = []

    def process_spec(spec_info: dict[str, Any]) -> Spec:
        spec = Spec(
            name=spec_info["name"], version=spec_info["version"], hash=spec_info["hash"]
        )
        return spec

    concrete_specs = {
        h: Spec.model_validate(v) for h, v in lockfile["concrete_specs"].items()
    }

    assigned_specs: set[str] = set()

    spec_blocks: list[list[Spec]] = []

    for root in lockfile["roots"]:
        spec = concrete_specs[root["hash"]]
        console.print(spec.markup)

        block: list[Spec] = []

        if flatten:
            for dep in spec.dependencies:
                full_dep = concrete_specs[dep.hash]
                if dep.is_build_only or full_dep.is_external:
                    continue

                already_assigned = dep.hash in assigned_specs

                if already_assigned:
                    console.print(
                        f"~> [bright_black italic]{full_dep.unformatted}[/bright_black italic]",
                        highlight=False,
                    )
                else:
                    console.print(f"~> {full_dep.markup}", highlight=False)
                    assigned_specs.add(dep.hash)
                    block.append(full_dep)
            console.print()

        block.append(spec)

        spec_blocks.append(block)

    template = Template(DOCKERFILE_TEMPLATE)

    # On x86_64, the Ubuntu archive snapshot of the pr-8 image build
    # (2026-06-28), so a rebuild installs the same package versions (bc and
    # wget are the ones not in the base image). apt maps ports.ubuntu.com
    # (aarch64) to no snapshot path, so aarch64 uses the live archive.
    preparation_script = """if [ -f /etc/os-release ]; then
    . /etc/os-release
    if [ "$ID" = "ubuntu" ]; then
    snapshot=""
    if [ "$(dpkg --print-architecture)" = "amd64" ]; then
      snapshot="--snapshot 20260628T221000Z"
    fi
    apt-get update $snapshot
    apt-get install $snapshot -y \\
      ninja-build \\
      ccache \\
      bc \\
      wget
    fi
fi"""

    preparation_script = preparation_script.replace("\\", "\\\\").replace("$", r"\$")

    by_package = {v["name"]: v for _, v in lockfile["concrete_specs"].items()}
    by_package.pop("git")
    if "git-lfs" in by_package:
        by_package.pop("git-lfs")

    dockerfile = template.render(
        base_image=base_image,
        preparation_script=preparation_script,
        specs=by_package,
        oci_url=oci_url,
        spec_blocks=spec_blocks,
        flatten=flatten,
    )

    if dockerfile is None:
        raise RuntimeError("Failed to render dockerfile template")

    if verbose:
        console.print(Panel(Syntax(dockerfile, "dockerfile"), title="Dockerfile"))

    if output is not None:
        output.write_text(dockerfile)
        console.print(
            f"Generated Dockerfile written to [bold]{output.resolve()}[/bold]"
        )


if __name__ == "__main__":
    app()

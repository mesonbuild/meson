#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Meson Development Team

from __future__ import annotations
import typing as T
from dataclasses import dataclass
from enum import Enum, IntEnum, IntFlag
from collections import defaultdict

from mesonbuild.hermetic.hermetic_platform import HermeticPlatformInstance
from mesonbuild.convert.common_defs import FlagScope, SelectInstance, SelectId, SelectKind
from mesonbuild.convert.instance.convert_instance_custom_target import ConvertInstanceCustomTarget
from mesonbuild.convert.instance.convert_instance_build_target import RustABI


class ConvertAttr(Enum):
    # Common attributes (1-100)
    INCLUDES = 1
    LDFLAGS = 2  # LinkOpts in Bazel
    NAME = 3
    OUT = 4
    PYTHON_MAIN = 5
    RUSTFLAGS = 6
    RUST_CRATE_NAME = 7
    RUST_CRATE_ROOT = 8
    RUST_EDITION = 9
    RUST_PROC_MACROS = 10
    SRCS = 11
    TOOLS = 12

    # Soong-specific attributes (101-200)
    SOONG_APEX_AVAILABLE = 101
    SOONG_BINDGEN_FLAGS = 102
    SOONG_CFLAGS = 103
    SOONG_CPPFLAGS = 104
    SOONG_CPP_STD = 105
    SOONG_C_STD = 106
    SOONG_DEFAULTS = 107
    SOONG_ENABLED = 108
    SOONG_EXPORT_GENERATED_HEADERS = 109
    SOONG_EXTRA_INCLUDE_DIR_DEPS = 110
    SOONG_GENERATED_HEADERS = 111
    SOONG_HANDLE_STATIC_INLINE = 112
    SOONG_HEADER_LIBS = 113
    SOONG_HOST_SUPPORTED = 114
    SOONG_LINKER_VERSION_SCRIPT = 115
    SOONG_PYTHON_LIBS = 116
    SOONG_RLIBS = 117
    SOONG_RUST_CFGS = 118
    SOONG_RUST_LIBS = 119
    SOONG_SHARED_LIBRARIES = 120
    SOONG_SOURCE_STEM = 121
    SOONG_STATIC_INLINE_LIBRARY = 122
    SOONG_STATIC_LIBRARIES = 123
    SOONG_STRICT_DEPS = 124
    SOONG_VENDOR = 125
    SOONG_VENDOR_AVAILABLE = 126
    SOONG_WHOLE_STATIC_LIBRARIES = 127
    SOONG_WRAPPER_SRC = 128

    # Bazel-specific attributes (201-300)
    BAZEL_DEPS = 201
    BAZEL_FLAGS = 202
    BAZEL_HDRS = 203


@dataclass
class SelectNode:
    select_ids: T.List[SelectId]
    select_tuples: T.List[T.Tuple[T.List[str], T.List[str]]]


class ConvertAttrNode:
    """Representation of target attributes.

    For example:

       inc = include_directories('common')
       srcs = files('common.c');
       if host_machine.system() == 'linux':
          inc += include_directories('linux')
          srcs += files('linux.c')
       elif host_machine.system == 'windows'
          inc += include_directories('windows')
          srcs += files('windows.c')

    If a build target uses both 'inc' and 'srcs', then it would
    have the 'inc'/'srcs' attributes.  These attributes would
    have a set of common values and conditional values.

    The conditionality is provided the platform-generated SelectInstances
    as well as the user-provided SelectInstances.
    """

    def __init__(self, attribute: ConvertAttr, no_sort: bool):
        self.attribute = attribute
        # When no_sort is True, preserve insertion order and duplicates using a list
        # instead of a sorted set.
        if no_sort:
            self.common_values: T.Union[T.List[str], T.Set[str]] = []
        else:
            self.common_values = set()
        self.grouped_select_instances: T.Dict[str, T.List[T.Set[SelectInstance]]] = defaultdict(
            list
        )
        self.all_select_instances: T.Dict[str, T.Set[SelectInstance]] = defaultdict(set)
        self.select_nodes: T.List[SelectNode] = []

    def add_common_values(self, values: T.List[str]) -> None:
        if isinstance(self.common_values, list):
            if not self.common_values:
                self.common_values.extend(values)
        else:
            self.common_values.update(values)

    def add_conditional_values(self, label: T.Set[SelectInstance],
                               values: T.List[str]) -> None:  # fmt: skip
        for value in values:
            self.grouped_select_instances[value].append(label)
            for select_instance in label:
                self.all_select_instances[value].add(select_instance)

    def consolidate_conditionals(self, select_instance_groups: T.List[T.Set[SelectInstance]],
                                 all_custom_defaults: T.Set[SelectInstance]) -> None:  # fmt: skip
        """
        Simplifies and organizes conditional attribute values after all project
        configurations have been processed.

        This method iterates through each attribute value and its associated
        conditional labels (`SelectInstance` objects). It intelligently determines
        if a value is truly conditional or if it's common to all configurations by
        checking against groups of conditions (e.g., al possible OSes,
        all architectures).

        For example, if a source file 'linux.c' is present in configurations for
        `{os:linux, arch:x86_64}` and `{os:linux, arch:aarch64}`, and the project
        is only configured for these two architectures, this method will deduce
        that 'linux.c' is only conditional on the OS. The redundant architecture
        conditions are removed.

        The final simplified condition is then stored in a `SelectNode`. If a value
        is found to be present in all possible configurations (i.e., it has no
        remaining unique conditions), it's moved from being conditional to the
        `common_values` set. This process ensures that the final build file output is
        as clean and minimal as possible.
        """
        for value, labels_list in self.grouped_select_instances.items():
            common_custom_instances: T.Optional[T.Set[SelectInstance]] = None
            for label in labels_list:
                custom_instances = {
                    inst for inst in label if inst.select_id.select_kind is SelectKind.CUSTOM
                }
                if common_custom_instances is None:
                    common_custom_instances = set(custom_instances)
                else:
                    common_custom_instances &= custom_instances

            processed_labels: T.List[T.Set[SelectInstance]] = []
            for label in labels_list:
                current_label = label.copy()
                # Remove any full group matches from the label
                for group in select_instance_groups:
                    if group.issubset(self.all_select_instances[value]):
                        current_label -= group

                # Remove common custom instances
                if common_custom_instances is not None:
                    for instance in common_custom_instances:
                        if instance in all_custom_defaults:
                            current_label -= {instance}

                if current_label:
                    processed_labels.append(current_label)

            if not processed_labels:
                if isinstance(self.common_values, list):
                    if value not in self.common_values:
                        self.common_values.append(value)
                else:
                    self.common_values.add(value)
            else:
                self.grouped_select_instances[value] = processed_labels
                for new_label in processed_labels:
                    select_ids: T.List[SelectId] = [
                        select_instance.select_id for select_instance in new_label
                    ]

                    select_ids.sort()
                    current_select_values = [
                        select_instance.value
                        for select_id in select_ids
                        for select_instance in new_label
                        if select_id == select_instance.select_id
                    ]

                    found = False
                    for select_node in self.select_nodes:
                        if select_ids == select_node.select_ids:
                            for existing_values, attribute_values in select_node.select_tuples:
                                if existing_values == current_select_values:
                                    if value not in attribute_values:
                                        attribute_values.append(value)
                                    found = True
                                    break
                            if not found:
                                select_node.select_tuples.append((current_select_values, [value]))
                                found = True
                            break

                    if not found:
                        self.select_nodes.append(
                            SelectNode(select_ids, [(current_select_values, [value])])
                        )

    def get_select_nodes(self) -> T.List[SelectNode]:
        if not self.common_values and not self.select_nodes:
            return []

        for select_node in self.select_nodes:
            default_strings: T.List[str] = ['default' for _ in select_node.select_ids]

            select_node.select_tuples.append((default_strings, []))

            for values, attribute_values in select_node.select_tuples:
                attribute_values.sort()

        return self.select_nodes

    def empty(self) -> bool:
        return bool(not self.common_values and not self.select_nodes)


# Determines the order in which ConvertTargets are emitted
class ConvertTargetType(IntEnum):
    FILEGROUP = 0
    PYTHON_BINARY = 1
    PYTHON_LIBRARY = 2
    CUSTOM_TARGET = 3
    CC_CUSTOM_TARGET = 4
    INCLUDE_DIRECTORY = 5
    FLAG = 6
    RUST_FLAG = 7
    STATIC_LIBRARY = 8
    SHARED_LIBRARY = 9
    EXECUTABLE = 10
    RUST_BINDGEN = 11
    RUST_PROC_MACRO = 12
    RUST_STATIC = 13
    RUST_DYNAMIC = 14
    RUST_EXECUTABLE = 15
    RUST_FFI_STATIC = 16
    RUST_FFI_SHARED = 17
    UNKNOWN = 18


class SoongTargetBlock(IntFlag):
    NONE = 0
    HOST_MULTILIB = 1
    ANDROID_MULTILIB = 2
    ANDROID_32_BIT = 4
    ANDROID_INSTALL = 8

    def has(self, flag: SoongTargetBlock) -> bool:
        return bool(self.value & flag.value)


class ConvertTarget:
    """Base class for all converted build targets"""

    def __init__(self, name: str, subdir: str):
        self.name = name
        self.subdir = subdir
        self.single_attributes: T.Dict[ConvertAttr, str] = {}
        self.attribute_nodes: T.Dict[ConvertAttr, ConvertAttrNode] = {}
        self.single_attributes[ConvertAttr.NAME] = f'"{name}"'
        self.target_type = ConvertTargetType.UNKNOWN
        self.soong_target_block: SoongTargetBlock = SoongTargetBlock.NONE
        self.platforms: T.Set[HermeticPlatformInstance] = set()
        self.flags: T.Dict[str, ConvertFlag] = {}

    def get_attribute_node(self, attribute: ConvertAttr,
                           no_sort: bool = False) -> ConvertAttrNode:  # fmt: skip
        if attribute not in self.attribute_nodes:
            self.attribute_nodes[attribute] = ConvertAttrNode(attribute, no_sort=no_sort)

        return self.attribute_nodes[attribute]

    def is_active_for_label(self, attribute: ConvertAttr,
                            label: T.Set[SelectInstance]) -> bool:  # fmt: skip
        """Checks if a target has any values defined for the specific label."""
        attr_node = self.attribute_nodes.get(attribute)
        if not attr_node:
            return False

        # If it has common values, it's active for all labels
        if attr_node.common_values:
            return True

        # Check if the exact current label was used to add values
        for labels_list in attr_node.grouped_select_instances.values():
            if label in labels_list:
                return True
        return False

    def finish(self, all_select_instance_groups: T.List[T.Set[SelectInstance]],
               all_custom_defaults: T.Set[SelectInstance]) -> None:  # fmt: skip
        for node in self.attribute_nodes.values():
            node.consolidate_conditionals(all_select_instance_groups, all_custom_defaults)

    def __lt__(self, other: ConvertTarget) -> bool:
        if self.target_type is not other.target_type:
            return self.target_type < other.target_type
        return self.name < other.name

    def emit(self) -> str:
        return ''


class ConvertFileGroup(ConvertTarget):
    def __init__(self, name: str, subdir: str):
        super().__init__(name, subdir)
        self.target_type = ConvertTargetType.FILEGROUP


class ConvertPythonBinary(ConvertTarget):
    def __init__(self, name: str, subdir: str):
        super().__init__(name, subdir)
        self.target_type = ConvertTargetType.PYTHON_BINARY


class ConvertCustomTarget(ConvertTarget):
    def __init__(self, name: str, subdir: str,
                 custom_target_instance: ConvertInstanceCustomTarget,
                 arch_variant: bool = False):  # fmt: skip
        super().__init__(name, subdir)
        self.cmd: str = ''
        self.instance = custom_target_instance
        self.target_type = (
            ConvertTargetType.CC_CUSTOM_TARGET if arch_variant else ConvertTargetType.CUSTOM_TARGET
        )


class ConvertFlag(ConvertTarget):
    def __init__(self, name: str, subdir: str, language: str, scope: FlagScope):
        super().__init__(name, subdir)
        self.language = language
        self.scope = scope
        if language == 'rust':
            self.target_type = ConvertTargetType.RUST_FLAG
        else:
            self.target_type = ConvertTargetType.FLAG


class ConvertIncludeDirectory(ConvertTarget):
    def __init__(self, name: str, subdir: str):
        super().__init__(name, subdir)
        self.target_type = ConvertTargetType.INCLUDE_DIRECTORY


class ConvertBuildTarget(ConvertTarget):
    def __init__(self, name: str, subdir: str, rust_abi: RustABI):
        super().__init__(name, subdir)
        self.rust_abi = rust_abi


class ConvertStaticLibrary(ConvertBuildTarget):
    def __init__(self, name: str, subdir: str, rust_abi: RustABI):
        super().__init__(name, subdir, rust_abi)
        if rust_abi is RustABI.RUST_STATIC:
            self.target_type = ConvertTargetType.RUST_STATIC
        elif rust_abi is RustABI.C:
            self.target_type = ConvertTargetType.RUST_FFI_STATIC
        else:
            self.target_type = ConvertTargetType.STATIC_LIBRARY


class ConvertSharedLibrary(ConvertBuildTarget):
    def __init__(self, name: str, subdir: str, rust_abi: RustABI):
        super().__init__(name, subdir, rust_abi)
        if rust_abi is RustABI.RUST_DYNAMIC:
            self.target_type = ConvertTargetType.RUST_DYNAMIC
        elif rust_abi is RustABI.C:
            self.target_type = ConvertTargetType.RUST_FFI_SHARED
        elif rust_abi is RustABI.PROC_MACRO:
            self.target_type = ConvertTargetType.RUST_PROC_MACRO
        else:
            self.target_type = ConvertTargetType.SHARED_LIBRARY


class ConvertExecutable(ConvertBuildTarget):
    def __init__(self, name: str, subdir: str, rust_abi: RustABI):
        super().__init__(name, subdir, rust_abi)
        if rust_abi is RustABI.BINARY:
            self.target_type = ConvertTargetType.RUST_EXECUTABLE
        else:
            self.target_type = ConvertTargetType.EXECUTABLE


class ConvertRustBindgen(ConvertTarget):
    def __init__(self, name: str, subdir: str):
        super().__init__(name, subdir)
        self.target_type = ConvertTargetType.RUST_BINDGEN

"""Frozen research-only geometry-list comparator from upstream dda6a46f1ea17c6fd5f820b5e6560a14b8826393.

The native production candidate no longer contains its redundant Floor path.
"""
from typing import List, Sequence, Union

import numpy as np
import shapely.ops
from pyproj import Transformer
from shapely import MultiPoint, Point, Polygon, affinity
from zarr import AsyncArray
from physrisk.data.zarr_reader import ArrayInfo, ZarrReader

def legacy_max_curves_selection(
    z: Union[AsyncArray, ArrayInfo],
    n_index: int,
    shapes: Sequence[Polygon],
    interpolation: str,
):
    """Image coordinates of the points sampled in each shape, the number of points
    per shape, and the coordinate selection to read for them."""
    transform, crs = ZarrReader._get_spatial_metadata(z)

    if crs.lower() != "epsg:4326":
        transproj = Transformer.from_crs("epsg:4326", crs, always_xy=True).transform
        shapes = [shapely.ops.transform(transproj, shape) for shape in shapes]

    matrix = np.array(~transform).reshape(3, 3).transpose()[:, :-1].reshape(6)

    transformed_shapes = [
        affinity.affine_transform(shape, matrix) for shape in shapes
    ]

    pixel_offset = 0.5 if interpolation != "floor" else 0.0
    multipoints = [
        MultiPoint(
            [
                (x - pixel_offset, y - pixel_offset)
                for x in range(
                    int(np.floor(shape.bounds[0])),
                    int(np.ceil(shape.bounds[2])) + 1,
                )
                for y in range(
                    int(np.floor(shape.bounds[1])),
                    int(np.ceil(shape.bounds[3])) + 1,
                )
            ]
        ).intersection(shape)
        for shape in transformed_shapes
    ]
    multipoints = [
        (
            Point(
                0.5 * (shape.bounds[0] + shape.bounds[2]),
                0.5 * (shape.bounds[1] + shape.bounds[3]),
            )
            if multipoint.is_empty
            else multipoint
        )
        for shape, multipoint in zip(transformed_shapes, multipoints)
    ]
    multipoints = [
        MultiPoint([(point.x, point.y)]) if isinstance(point, Point) else point
        for point in multipoints
    ]

    if interpolation == "floor":
        image_coords = np.floor(
            np.array(
                [
                    [point.x, point.y]
                    for multipoint in multipoints
                    for point in multipoint.geoms
                ]
            ).transpose()
        ).astype(int)
        image_coords[0, :] %= z.shape[2]
        selection = ZarrReader._floor_selection(z.shape, image_coords, n_index)
    else:
        multipoints = [
            multipoint.union(
                transformed_shape
                if isinstance(transformed_shape, Point)
                else MultiPoint(transformed_shape.exterior.coords)
            )
            for transformed_shape, multipoint in zip(
                transformed_shapes, multipoints
            )
        ]
        image_coords = np.array(
            [
                [point.x, point.y]
                for multipoint in multipoints
                for point in multipoint.geoms
            ]
        ).transpose()
        selection = ZarrReader._frac_coordinates_selection(
            z.shape, image_coords, n_index
        )

    points_per_shape = [len(multipoint.geoms) for multipoint in multipoints]
    return image_coords, points_per_shape, selection

def legacy_max_curves_from_data(
    data: np.ndarray,
    image_coords: np.ndarray,
    points_per_shape: List[int],
    n_index: int,
    interpolation: str,
) -> np.ndarray:
    if interpolation == "floor":
        curves = data.reshape(image_coords.shape[1], n_index)
    else:
        curves = ZarrReader._interpolate_frac_coordinates(
            data, image_coords, interpolation
        )
    points_per_shape_cumulated = np.cumsum(points_per_shape)
    return np.array(
        [
            np.nanmax(curves[index - number_of_points : index, :], axis=0)
            for number_of_points, index in zip(
                points_per_shape, points_per_shape_cumulated
            )
        ]
    )

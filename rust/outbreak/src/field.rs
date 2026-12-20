//! Where the agents are on the page, and who talks to whom.

use agentbus_core::AgentId;

use crate::random::Random;

/// Agents work in teams of about this many.
const TEAM: usize = 170;
/// The space between two teams, in distances between neighbors.
const GAP: f32 = 1.9;

pub type Point = [f32; 2];

/// A part of the page that has to stay empty, because there is text.
#[derive(Clone, Copy, Debug, Default)]
pub struct Hole {
    pub x: f32,
    pub y: f32,
    pub width: f32,
    pub height: f32,
}

impl Hole {
    fn wider_by(&self, margin: f32) -> Self {
        Self {
            x: self.x - margin,
            y: self.y - margin,
            width: self.width + 2.0 * margin,
            height: self.height + 2.0 * margin,
        }
    }

    fn contains(&self, [x, y]: Point) -> bool {
        (self.x..self.x + self.width).contains(&x) && (self.y..self.y + self.height).contains(&y)
    }
}

#[derive(Default)]
pub struct Field {
    pub places: Vec<Point>,
    /// The distance between neighbors.
    pub spacing: f32,
    /// The members of a team have consecutive numbers. This is where each team begins,
    /// and at the end, the number of agents.
    begins: Vec<usize>,
    team_of: Vec<u32>,
    centers: Centers,
}

impl Field {
    /// Spread agents evenly over the page, with narrow gaps between teams.
    pub fn new(
        agents: usize,
        width: f32,
        height: f32,
        holes: &[Hole],
        random: &mut Random,
    ) -> Self {
        let total = width * height;
        let free = holes.iter().fold(total, |area, hole| area - hole.width * hole.height);
        let teams = agents as f32 / TEAM as f32 * total / free;
        let centers = Centers::new(teams as usize, width, height, holes, random);
        let mut spacing = (free / agents as f32).sqrt();
        let mut placed = Vec::new();
        // The gaps and the holes take up space too, so it takes a few attempts.
        for attempt in 0..12 {
            placed = place(width, height, spacing, holes, &centers);
            let ratio = placed.len() as f32 / agents as f32;
            if (1.0..1.004).contains(&ratio) || (attempt > 8 && ratio >= 1.0) {
                break;
            }
            spacing *= (ratio / 1.002).sqrt();
        }
        while placed.len() > agents {
            placed.swap_remove(random.below(placed.len()));
        }
        placed.sort_by_key(|(team, _)| *team);

        let mut begins = vec![0; centers.points.len() + 1];
        for (team, _) in &placed {
            begins[*team as usize + 1] += 1;
        }
        for team in 1..begins.len() {
            begins[team] += begins[team - 1];
        }
        let mut shake = || spacing * random.between(-0.16, 0.16);
        Self {
            places: placed.iter().map(|(_, [x, y])| [x + shake(), y + shake()]).collect(),
            team_of: placed.iter().map(|(team, _)| *team).collect(),
            spacing,
            begins,
            centers,
        }
    }

    pub fn nearest(&self, to: Point) -> AgentId {
        let nearest = (0..self.places.len())
            .min_by(|a, b| distance(self.places[*a], to).total_cmp(&distance(self.places[*b], to)));
        nearest.unwrap_or(0) as AgentId
    }

    /// Someone for this agent to write to. Mostly from its own team, sometimes from one
    /// nearby, and now and then from anywhere.
    pub fn contact(&self, agent: AgentId, random: &mut Random) -> AgentId {
        let agent = agent as usize;
        let choice = random.fraction();
        let team = if choice < 0.7 {
            self.team_of[agent]
        } else if choice < 0.9 {
            let reach = self.centers.cell * random.between(0.6, 1.7);
            let (sin, cos) = random.between(0.0, std::f32::consts::TAU).sin_cos();
            let [x, y] = self.places[agent];
            self.centers.nearest([x + reach * cos, y + reach * sin]).0
        } else {
            *random.pick(&self.team_of)
        };
        let (mut begin, mut end) = (self.begins[team as usize], self.begins[team as usize + 1]);
        if end - begin < 2 {
            // This team is hidden behind the text.
            (begin, end) = (0, self.places.len());
        }
        let other = begin + random.below(end - begin);
        let other = if other != agent {
            other
        } else if agent + 1 < end {
            agent + 1
        } else {
            begin
        };
        other as AgentId
    }
}

/// All places on a hexagonal grid that are free, and the team each belongs to.
fn place(
    width: f32,
    height: f32,
    spacing: f32,
    holes: &[Hole],
    centers: &Centers,
) -> Vec<(u32, Point)> {
    let mut placed = Vec::new();
    let row_height = spacing * 0.866;
    let rows = (height / row_height) as usize;
    let columns = (width / spacing) as usize;
    for row in 0..rows {
        for column in 0..columns {
            let shift = if row % 2 == 0 { 0.25 } else { 0.75 };
            let point = [(column as f32 + shift) * spacing, (row as f32 + 0.5) * row_height];
            if holes.iter().any(|hole| hole.contains(point)) {
                continue;
            }
            let (team, to_border) = centers.nearest(point);
            if to_border > spacing * GAP / 2.0 && !centers.hidden[team as usize] {
                placed.push((team, point));
            }
        }
    }
    placed
}

/// The middle of each team. An agent belongs to the nearest one.
#[derive(Default)]
struct Centers {
    points: Vec<Point>,
    /// Whole teams make way for text, so that the edge looks natural.
    hidden: Vec<bool>,
    /// There is one center in each cell of a square grid.
    cell: f32,
    columns: usize,
    rows: usize,
}

impl Centers {
    fn new(teams: usize, width: f32, height: f32, holes: &[Hole], random: &mut Random) -> Self {
        let cell = (width * height / teams.max(1) as f32).sqrt();
        let (columns, rows) =
            ((width / cell).ceil() as usize + 1, (height / cell).ceil() as usize + 1);
        let mut points = Vec::with_capacity(columns * rows);
        for row in 0..rows {
            for column in 0..columns {
                let place = |n: usize, shake: f32| (n as f32 + shake) * cell;
                points.push([
                    place(column, random.between(0.04, 0.96)),
                    place(row, random.between(0.04, 0.96)),
                ]);
            }
        }
        let holes: Vec<Hole> = holes.iter().map(|hole| hole.wider_by(cell * 0.75)).collect();
        let hidden = points.iter().map(|p| holes.iter().any(|hole| hole.contains(*p))).collect();
        Self { points, hidden, cell, columns, rows }
    }

    /// The team at this place, and the distance to the border with the next one.
    fn nearest(&self, point: Point) -> (u32, f32) {
        let around = |x: f32, count: usize| {
            let middle = ((x / self.cell).max(0.0) as usize).min(count - 1);
            middle.saturating_sub(2)..(middle + 3).min(count)
        };
        let columns = around(point[0], self.columns);
        let (mut first, mut second) = ((0, f32::MAX), (0, f32::MAX));
        for row in around(point[1], self.rows) {
            for column in columns.clone() {
                let team = row * self.columns + column;
                let distance = distance(self.points[team], point);
                if distance < first.1 {
                    second = first;
                    first = (team, distance);
                } else if distance < second.1 {
                    second = (team, distance);
                }
            }
        }
        let apart = distance(self.points[first.0], self.points[second.0]).sqrt();
        (first.0 as u32, (second.1 - first.1) / (2.0 * apart).max(0.001))
    }
}

/// Squared, which is enough to compare them.
fn distance([ax, ay]: Point, [bx, by]: Point) -> f32 {
    (ax - bx) * (ax - bx) + (ay - by) * (ay - by)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn there_is_a_place_for_everyone_on_any_screen() {
        for (width, height) in [(390.0, 700.0), (1280.0, 720.0), (2560.0, 1300.0), (320.0, 480.0)] {
            let holes = [Hole { x: 0.0, y: 0.0, width: width * 0.6, height: 120.0 }];
            let mut random = Random(1);
            let field = Field::new(100_000, width, height, &holes, &mut random);
            assert_eq!(field.places.len(), 100_000);
            let inside = |[x, y]: Point| {
                (-1.0..width + 1.0).contains(&x) && (-1.0..height + 1.0).contains(&y)
            };
            assert!(field.places.iter().all(|place| inside(*place)));
            for agent in (0..100_000).step_by(997) {
                assert!((0..50).all(|_| field.contact(agent, &mut random) != agent));
                let found = field.nearest(field.places[agent as usize]);
                assert_eq!(found, agent);
            }
        }
    }
}
